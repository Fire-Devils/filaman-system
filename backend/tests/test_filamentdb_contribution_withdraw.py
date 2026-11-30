"""Eigene Einreichung an die FilaMan-DB zurückziehen (API + Abgleich). Kein echter Aufruf, nur MockTransport."""

import httpx
import pytest
from sqlalchemy import select

from app.models import FilamentDBContribution, Manufacturer, User
from app.services import filamentdb_contrib_client as client_mod
from app.services import filamentdb_contribution_service as svc
from tests.test_filamentdb_contribution_fixes import _rows, _token_user_id
from tests.test_filamentdb_contributions import (  # noqa: F401
    BASE,
    FakeDB,
    _h,
    _isolated_key,
    _linked_mfr,
    _save_token,
    _submit,
    entities,
    fake_db,
)
from tests.test_rbac import _create_session  # noqa: F401


def _with_withdraw(fake, *, response=None, calls=None):
    """Handler, der POST /me/submissions/{id}/withdraw beantwortet, den Rest an FakeDB gibt."""
    orig = fake.handler

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1")
        if request.method == "POST" and path.startswith("/me/submissions/") and path.endswith("/withdraw"):
            sid = int(path.split("/")[3])
            if calls is not None:
                calls.append(sid)
            if response is not None:
                return response
            if sid in fake.submissions:
                fake.submissions[sid]["status"] = "withdrawn"
            return httpx.Response(200, json={"submission_id": sid, "status": "withdrawn"})
        if request.method == "GET" and path == "/me/submissions":
            ids = [int(i) for i in request.url.params["ids"].split(",")]
            items = [
                {k: v for k, v in fake.submissions[i].items() if k != "body"}
                for i in ids
                if fake.submissions[i]["status"] != "withdrawn" or request.url.params.get("include_withdrawn") == "true"
            ]
            return httpx.Response(200, json=items)
        return orig(request)

    return handler


def _use(monkeypatch, handler):
    monkeypatch.setattr(client_mod, "_TRANSPORT", httpx.MockTransport(handler))


def _err(resp):
    return resp.json()["detail"]["code"]


async def _withdraw(client, csrf, row_id):
    return await client.post(f"{BASE}/contributions/{row_id}/withdraw", headers=_h(csrf))


async def _list(client):
    return (await client.get(f"{BASE}/contributions")).json()["items"]


@pytest.mark.asyncio
async def test_withdraw_pending_create_removes_row(auth_client, fake_db, entities, db_session, monkeypatch):
    client, csrf = auth_client
    await _save_token(client, csrf)
    calls = []
    _use(monkeypatch, _with_withdraw(fake_db, calls=calls))
    mfr = entities["mfr"]
    row = (await _submit(client, csrf, "manufacturer", mfr.id)).json()
    assert row["status"] == "pending"
    resp = await _withdraw(client, csrf, row["id"])
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"withdrawn": True, "id": row["id"], "removed_ids": [row["id"]]}
    assert calls == [row["remote_submission_id"]]
    assert await _rows(db_session) == []


@pytest.mark.asyncio
async def test_withdraw_update_goes_back_to_linked_and_changed(auth_client, fake_db, entities, db_session, monkeypatch):
    client, csrf = auth_client
    await _save_token(client, csrf)
    _use(monkeypatch, _with_withdraw(fake_db))
    await _linked_mfr(db_session, entities, status="linked")
    mfr = entities["mfr"]
    mfr.name = "Acme Neu"
    await db_session.commit()
    fake_db.manufacturers[3] = {"id": 3, "name": "Acme", "url": "https://acme.example"}
    row = (await _submit(client, csrf, "manufacturer", mfr.id)).json()
    assert row["status"] == "pending" and row["remote_submission_id"]
    resp = await _withdraw(client, csrf, row["id"])
    assert resp.status_code == 200, resp.text
    assert resp.json()["removed_ids"] == [row["id"]]
    (item,) = await _list(client)
    assert item["status"] == "linked"
    assert item["remote_submission_id"] is None
    assert item["last_error"] is None
    assert item["remote_entity_id"] == 3
    assert item["changed"] is True  # Update kann erneut gesendet werden


@pytest.mark.asyncio
async def test_withdraw_dependency_removes_waiting_dependents_and_is_not_resent(
    auth_client, fake_db, entities, db_session, monkeypatch
):
    client, csrf = auth_client
    await _save_token(client, csrf)
    _use(monkeypatch, _with_withdraw(fake_db))
    # Hersteller bleibt ohne Treffer -> Filament wartet auf den Hersteller.
    fil = (await _submit(client, csrf, "filament", entities["fil"].id)).json()
    rows = {r.entity_type: r for r in await _rows(db_session)}
    assert rows["manufacturer"].status == "pending" and rows["filament"].status == "waiting"
    sent_before = len(fake_db.sent("POST", "/contribute"))
    resp = await _withdraw(client, csrf, rows["manufacturer"].id)
    assert resp.status_code == 200, resp.text
    assert set(resp.json()["removed_ids"]) == {rows["manufacturer"].id, rows["filament"].id}
    assert await _rows(db_session) == []
    # Folgender Abgleich sendet nichts erneut.
    assert (await client.post(f"{BASE}/contributions/refresh", headers=_h(csrf))).status_code == 200
    assert len(fake_db.sent("POST", "/contribute")) == sent_before
    assert await _rows(db_session) == []
    assert fil["status"] == "waiting"


@pytest.mark.asyncio
async def test_withdraw_waiting_without_remote_id_is_local_only(auth_client, fake_db, entities, db_session, monkeypatch):
    client, csrf = auth_client
    await _save_token(client, csrf)
    calls = []
    _use(monkeypatch, _with_withdraw(fake_db, calls=calls))
    await _submit(client, csrf, "filament", entities["fil"].id)
    rows = {r.entity_type: r for r in await _rows(db_session)}
    resp = await _withdraw(client, csrf, rows["filament"].id)
    assert resp.status_code == 200, resp.text
    assert calls == []
    assert [r.entity_type for r in await _rows(db_session)] == ["manufacturer"]


@pytest.mark.asyncio
async def test_withdraw_pending_without_remote_id_is_local_only(auth_client, fake_db, entities, db_session, monkeypatch):
    client, csrf = auth_client
    calls = []
    _use(monkeypatch, _with_withdraw(fake_db, calls=calls))
    await _save_token(client, csrf)
    uid = await _token_user_id(db_session)
    db_session.add(FilamentDBContribution(entity_type="manufacturer", local_id=entities["mfr"].id, status="pending", created_by=uid))
    await db_session.commit()
    row_id = (await _rows(db_session))[0].id
    resp = await _withdraw(client, csrf, row_id)
    assert resp.status_code == 200, resp.text
    assert calls == [] and await _rows(db_session) == []


@pytest.mark.asyncio
async def test_waiting_row_with_old_remote_id_is_withdrawn_remotely(auth_client, fake_db, entities, db_session, monkeypatch):
    client, csrf = auth_client
    await _save_token(client, csrf)
    calls = []
    _use(monkeypatch, _with_withdraw(fake_db, calls=calls))
    uid = await _token_user_id(db_session)
    db_session.add(
        FilamentDBContribution(
            entity_type="manufacturer", local_id=entities["mfr"].id, status="waiting",
            remote_submission_id=777, created_by=uid,
        )
    )
    await db_session.commit()
    row_id = (await _rows(db_session))[0].id
    resp = await _withdraw(client, csrf, row_id)
    assert resp.status_code == 200, resp.text
    assert calls == [777]
    assert await _rows(db_session) == []


@pytest.mark.asyncio
async def test_remote_404_submission_not_found_removes_locally(auth_client, fake_db, entities, db_session, monkeypatch):
    client, csrf = auth_client
    await _save_token(client, csrf)
    row = (await _submit(client, csrf, "manufacturer", entities["mfr"].id)).json()
    gone = httpx.Response(404, json={"detail": {"code": "submission_not_found", "message": "x"}})
    _use(monkeypatch, _with_withdraw(fake_db, response=gone))
    resp = await _withdraw(client, csrf, row["id"])
    assert resp.status_code == 200, resp.text
    assert await _rows(db_session) == []


@pytest.mark.asyncio
async def test_old_server_plain_404_keeps_row(auth_client, fake_db, entities, db_session, monkeypatch):
    client, csrf = auth_client
    await _save_token(client, csrf)
    row = (await _submit(client, csrf, "manufacturer", entities["mfr"].id)).json()
    _use(monkeypatch, _with_withdraw(fake_db, response=httpx.Response(404, json={"detail": "Not Found"})))
    resp = await _withdraw(client, csrf, row["id"])
    assert resp.status_code == 400 and _err(resp) == "filamentdb_withdraw_unsupported"
    (kept,) = await _rows(db_session)
    assert kept.status == "pending" and kept.remote_submission_id == row["remote_submission_id"]


@pytest.mark.asyncio
async def test_invalid_status_refreshes_and_reports_decision(auth_client, fake_db, entities, db_session, monkeypatch):
    client, csrf = auth_client
    await _save_token(client, csrf)
    row = (await _submit(client, csrf, "manufacturer", entities["mfr"].id)).json()
    fake_db.approve(row["remote_submission_id"], 55)
    conflict = httpx.Response(409, json={"detail": {"code": "invalid_status", "message": "decided"}})
    _use(monkeypatch, _with_withdraw(fake_db, response=conflict))
    resp = await _withdraw(client, csrf, row["id"])
    assert resp.status_code == 409 and _err(resp) == "contribution_already_decided"
    (kept,) = await _rows(db_session)
    assert kept.status == "approved"  # Liste zeigt die Entscheidung


@pytest.mark.asyncio
async def test_transient_error_leaves_row_unchanged(auth_client, fake_db, entities, db_session, monkeypatch):
    client, csrf = auth_client
    await _save_token(client, csrf)
    row = (await _submit(client, csrf, "manufacturer", entities["mfr"].id)).json()
    boom = httpx.Response(503, json={"detail": {"code": "boom", "message": "x"}})
    _use(monkeypatch, _with_withdraw(fake_db, response=boom))
    resp = await _withdraw(client, csrf, row["id"])
    assert resp.status_code == 503
    (kept,) = await _rows(db_session)
    assert kept.status == "pending" and kept.remote_submission_id == row["remote_submission_id"]


@pytest.mark.asyncio
async def test_not_withdrawable_statuses_and_unknown_and_foreign(auth_client, fake_db, entities, db_session, monkeypatch):
    client, csrf = auth_client
    await _save_token(client, csrf)
    calls = []
    _use(monkeypatch, _with_withdraw(fake_db, calls=calls))
    uid = await _token_user_id(db_session)
    other = User(email="o@example.com", password_hash="x", is_active=True)
    db_session.add(other)
    await db_session.flush()
    mfr = entities["mfr"]
    fil = entities["fil"]
    db_session.add_all(
        [
            FilamentDBContribution(entity_type="manufacturer", local_id=mfr.id, status="approved", remote_submission_id=1, created_by=uid),
            FilamentDBContribution(entity_type="filament", local_id=fil.id, status="pending", remote_submission_id=2, created_by=other.id),
        ]
    )
    await db_session.commit()
    rows = {r.entity_type: r for r in await _rows(db_session)}
    resp = await _withdraw(client, csrf, rows["manufacturer"].id)
    assert resp.status_code == 409 and _err(resp) == "contribution_not_withdrawable"
    resp = await _withdraw(client, csrf, rows["filament"].id)  # fremde Zeile
    assert resp.status_code == 404
    assert (await _withdraw(client, csrf, 99999)).status_code == 404
    assert calls == []
    assert len(await _rows(db_session)) == 2


@pytest.mark.asyncio
async def test_withdraw_requires_csrf_and_login(client):
    resp = await client.post(f"{BASE}/contributions/1/withdraw")
    assert resp.status_code in (401, 403)


@pytest.mark.asyncio
async def test_dependents_of_other_users_only_lose_dependency(auth_client, fake_db, entities, db_session, monkeypatch):
    client, csrf = auth_client
    await _save_token(client, csrf)
    _use(monkeypatch, _with_withdraw(fake_db))
    uid = await _token_user_id(db_session)
    other = User(email="o2@example.com", password_hash="x", is_active=True)
    db_session.add(other)
    await db_session.flush()
    mfr = (await _submit(client, csrf, "manufacturer", entities["mfr"].id)).json()
    db_session.add(
        FilamentDBContribution(entity_type="filament", local_id=entities["fil"].id, status="waiting", depends_on_id=mfr["id"], created_by=other.id)
    )
    await db_session.commit()
    resp = await _withdraw(client, csrf, mfr["id"])
    assert resp.status_code == 200, resp.text
    (left,) = await _rows(db_session)
    assert left.entity_type == "filament" and left.depends_on_id is None and left.status == "waiting"
    assert uid != other.id


@pytest.mark.asyncio
async def test_withdrawn_on_website_is_removed_by_refresh(auth_client, fake_db, entities, db_session, monkeypatch):
    client, csrf = auth_client
    await _save_token(client, csrf)
    _use(monkeypatch, _with_withdraw(fake_db))
    await _submit(client, csrf, "filament", entities["fil"].id)
    rows = {r.entity_type: r for r in await _rows(db_session)}
    fake_db.submissions[rows["manufacturer"].remote_submission_id]["status"] = "withdrawn"
    sent_before = len(fake_db.sent("POST", "/contribute"))
    resp = await client.post(f"{BASE}/contributions/refresh", headers=_h(csrf))
    assert resp.status_code == 200, resp.text
    assert resp.json()["items"] == []
    assert await _rows(db_session) == []
    assert len(fake_db.sent("POST", "/contribute")) == sent_before  # Filament nicht erneut gesendet
    assert await db_session.scalar(select(Manufacturer.id).where(Manufacturer.id == entities["mfr"].id))


@pytest.mark.asyncio
async def test_include_withdrawn_is_sent_with_refresh_query(auth_client, fake_db, entities, db_session, monkeypatch):
    client, csrf = auth_client
    await _save_token(client, csrf)
    seen = []
    orig = _with_withdraw(fake_db)

    def handler(request):
        if request.url.path.endswith("/me/submissions"):
            seen.append(request.url.params.get("include_withdrawn"))
        return orig(request)

    _use(monkeypatch, handler)
    await _submit(client, csrf, "manufacturer", entities["mfr"].id)
    await client.post(f"{BASE}/contributions/refresh", headers=_h(csrf))
    assert seen == ["true"]


def test_service_exports():
    assert svc.WITHDRAWABLE_STATUSES == ("pending", "waiting", "changes_requested")


@pytest.mark.asyncio
async def test_refresh_leaves_row_with_changed_remote_id_untouched(auth_client, fake_db, entities, db_session, monkeypatch):
    client, csrf = auth_client
    await _save_token(client, csrf)
    _use(monkeypatch, _with_withdraw(fake_db))
    row = (await _submit(client, csrf, "manufacturer", entities["mfr"].id)).json()
    fake_db.submissions[row["remote_submission_id"]]["status"] = "withdrawn"
    orig = svc._apply_remote_withdrawals

    async def resubmitted(db, user_id, withdrawn, kept):
        # Zwischen Abfrage und Lock wurde die Zeile neu eingereicht.
        r = await db.get(FilamentDBContribution, row["id"])
        r.remote_submission_id = 9999
        await db.commit()
        return await orig(db, user_id, withdrawn, kept)

    monkeypatch.setattr(svc, "_apply_remote_withdrawals", resubmitted)
    resp = await client.post(f"{BASE}/contributions/refresh", headers=_h(csrf))
    assert resp.status_code in (200, 502), resp.text
    (kept,) = await _rows(db_session)
    assert kept.remote_submission_id == 9999 and kept.status == "pending"


@pytest.mark.asyncio
async def test_withdrawn_is_applied_even_when_another_chunk_fails(auth_client, fake_db, entities, db_session, monkeypatch):
    client, csrf = auth_client
    await _save_token(client, csrf)
    monkeypatch.setattr(svc, "SUBMISSIONS_CHUNK", 1)
    base = _with_withdraw(fake_db)
    row = (await _submit(client, csrf, "manufacturer", entities["mfr"].id)).json()
    fake_db.submissions[row["remote_submission_id"]]["status"] = "withdrawn"
    uid = await _token_user_id(db_session)
    db_session.add(
        FilamentDBContribution(entity_type="filament", local_id=entities["fil"].id, status="pending", remote_submission_id=4242, created_by=uid)
    )
    await db_session.commit()

    def handler(request):
        if request.url.path.endswith("/me/submissions") and request.url.params["ids"] == "4242":
            return httpx.Response(500, json={"detail": {"code": "boom", "message": "x"}})
        return base(request)

    _use(monkeypatch, handler)
    resp = await client.post(f"{BASE}/contributions/refresh", headers=_h(csrf))
    assert resp.status_code == 500
    rows = await _rows(db_session)
    assert [r.entity_type for r in rows] == ["filament"]  # Hersteller entfernt, Filament unverändert
    assert rows[0].status == "pending"


@pytest.mark.asyncio
async def test_linked_main_row_clears_foreign_dependents(auth_client, fake_db, entities, db_session, monkeypatch):
    client, csrf = auth_client
    await _save_token(client, csrf)
    _use(monkeypatch, _with_withdraw(fake_db))
    await _linked_mfr(db_session, entities, status="linked")
    mfr = entities["mfr"]
    mfr.name = "Acme Neu"
    await db_session.commit()
    row = (await _submit(client, csrf, "manufacturer", mfr.id)).json()
    other = User(email="o3@example.com", password_hash="x", is_active=True)
    db_session.add(other)
    await db_session.flush()
    db_session.add(
        FilamentDBContribution(entity_type="filament", local_id=entities["fil"].id, status="waiting", depends_on_id=row["id"], created_by=other.id)
    )
    await db_session.commit()
    resp = await _withdraw(client, csrf, row["id"])
    assert resp.status_code == 200, resp.text
    rows = {r.entity_type: r for r in await _rows(db_session)}
    assert rows["manufacturer"].status == "linked"
    assert rows["filament"].depends_on_id is None and rows["filament"].status == "waiting"
