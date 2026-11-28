"""Manual link between a local manufacturer and a FilamentDB manufacturer."""

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.api.v1 import filamentdb_proxy
from app.models import Manufacturer


async def _maker(db_session, name, custom_fields=None):
    maker = Manufacturer(name=name, custom_fields=custom_fields)
    db_session.add(maker)
    await db_session.commit()
    await db_session.refresh(maker)
    return maker


def _fake_fdb(monkeypatch, known):
    async def fake(path, params=None, *, client=None):
        fdb_id = int(path.rsplit("/", 1)[1])
        if fdb_id not in known:
            raise HTTPException(404, detail={"code": "filamentdb_error", "message": "x"})
        return {"id": fdb_id, "name": known[fdb_id]}

    monkeypatch.setattr(filamentdb_proxy, "_proxy_get", fake)


@pytest.mark.asyncio
async def test_link_sets_id_and_keeps_name(auth_client, db_session, monkeypatch):
    client, csrf = auth_client
    _fake_fdb(monkeypatch, {7: "Real Name"})
    maker = await _maker(db_session, "Renamed", {"other": 1, "filamentdb_id": 3})
    resp = await client.put(
        f"/api/v1/manufacturers/{maker.id}/filamentdb-link",
        json={"fdb_manufacturer_id": 7},
        headers={"X-CSRF-Token": csrf},
    )
    assert resp.status_code == 200
    assert resp.json()["fdb_name"] == "Real Name"
    await db_session.refresh(maker)
    assert maker.name == "Renamed"
    assert maker.custom_fields == {"other": 1, "filamentdb_id": 7}


@pytest.mark.asyncio
async def test_link_updates_catalog_source_and_unlink_removes_both(auth_client, db_session, monkeypatch):
    client, csrf = auth_client
    _fake_fdb(monkeypatch, {7: "Real Name"})
    maker = await _maker(
        db_session, "M", {"filamentdb_id": 3, "catalog_sources": {"filamentdb": {"id": 3, "snapshot": {}}, "x": {"id": 1}}}
    )
    url = f"/api/v1/manufacturers/{maker.id}/filamentdb-link"
    await client.put(url, json={"fdb_manufacturer_id": 7}, headers={"X-CSRF-Token": csrf})
    await db_session.refresh(maker)
    assert maker.custom_fields["catalog_sources"]["filamentdb"] == {"id": 7}
    resp = await client.delete(url, headers={"X-CSRF-Token": csrf})
    assert resp.status_code == 204
    await db_session.refresh(maker)
    assert maker.custom_fields == {"catalog_sources": {"x": {"id": 1}}}


@pytest.mark.asyncio
async def test_link_unknown_fdb_id_is_422(auth_client, db_session, monkeypatch):
    client, csrf = auth_client
    _fake_fdb(monkeypatch, {})
    maker = await _maker(db_session, "M")
    resp = await client.put(
        f"/api/v1/manufacturers/{maker.id}/filamentdb-link",
        json={"fdb_manufacturer_id": 99},
        headers={"X-CSRF-Token": csrf},
    )
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "filamentdb_manufacturer_not_found"


@pytest.mark.asyncio
async def test_link_fdb_unreachable_passes_error_through(auth_client, db_session, monkeypatch):
    client, csrf = auth_client

    async def down(path, params=None, *, client=None):
        raise HTTPException(502, detail={"code": "filamentdb_unreachable", "message": "x"})

    monkeypatch.setattr(filamentdb_proxy, "_proxy_get", down)
    maker = await _maker(db_session, "M")
    resp = await client.put(
        f"/api/v1/manufacturers/{maker.id}/filamentdb-link",
        json={"fdb_manufacturer_id": 1},
        headers={"X-CSRF-Token": csrf},
    )
    assert resp.status_code == 502


@pytest.mark.asyncio
async def test_link_id_used_by_other_manufacturer_is_409(auth_client, db_session, monkeypatch):
    client, csrf = auth_client
    _fake_fdb(monkeypatch, {7: "Real"})
    await _maker(db_session, "Holder", {"filamentdb_id": 7})
    maker = await _maker(db_session, "Other")
    resp = await client.put(
        f"/api/v1/manufacturers/{maker.id}/filamentdb-link",
        json={"fdb_manufacturer_id": 7},
        headers={"X-CSRF-Token": csrf},
    )
    assert resp.status_code == 409
    assert "Holder" in resp.json()["detail"]["message"]


@pytest.mark.asyncio
async def test_link_missing_manufacturer_is_404_and_bad_body_422(auth_client, monkeypatch):
    client, csrf = auth_client
    _fake_fdb(monkeypatch, {7: "Real"})
    h = {"X-CSRF-Token": csrf}
    assert (await client.put("/api/v1/manufacturers/9999/filamentdb-link", json={"fdb_manufacturer_id": 7}, headers=h)).status_code == 404
    assert (await client.put("/api/v1/manufacturers/9999/filamentdb-link", json={"fdb_manufacturer_id": 0}, headers=h)).status_code == 422


@pytest.mark.asyncio
async def test_link_and_unlink_require_manufacturers_update(client, db_session, monkeypatch):
    from app.core.security import generate_token_secret, hash_password, hash_token
    from app.models import Role, User, UserRole, UserSession

    _fake_fdb(monkeypatch, {7: "Real"})
    viewer = User(
        email="viewer-link@example.com",
        password_hash=hash_password("testpassword"),
        display_name="Viewer",
        is_superadmin=False,
        is_active=True,
    )
    db_session.add(viewer)
    await db_session.commit()
    await db_session.refresh(viewer)
    role = (await db_session.execute(select(Role).where(Role.key == "viewer"))).scalar_one()
    db_session.add(UserRole(user_id=viewer.id, role_id=role.id))
    secret = generate_token_secret()
    session = UserSession(user_id=viewer.id, session_token_hash=hash_token(secret))
    db_session.add(session)
    await db_session.commit()
    await db_session.refresh(session)
    csrf = generate_token_secret()
    client.cookies.set("session_id", f"sess.{session.id}.{secret}")
    client.cookies.set("csrf_token", csrf)
    maker = await _maker(db_session, "M", {"filamentdb_id": 3})
    url = f"/api/v1/manufacturers/{maker.id}/filamentdb-link"
    assert (await client.put(url, json={"fdb_manufacturer_id": 7}, headers={"X-CSRF-Token": csrf})).status_code == 403
    assert (await client.delete(url, headers={"X-CSRF-Token": csrf})).status_code == 403
    await db_session.refresh(maker)
    assert maker.custom_fields == {"filamentdb_id": 3}
