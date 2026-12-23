"""Community-Beiträge an die FilaMan-DB (Etappe 4): Schlüssel, Token, Senden, Abgleich."""

import json
import stat

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from app.core import app_secret
from app.models import (
    Color,
    Filament,
    FilamentPrinterParam,
    FilamentColor,
    FilamentDBContribution,
    FilamentPrinterProfile,
    Manufacturer,
    Printer,
    Spool,
    SpoolStatus,
)
from app.services import filamentdb_contrib_client as client_mod
from tests.test_rbac import _create_session, viewer_auth_client, viewer_user  # noqa: F401

TOKEN = "fdb_" + "a" * 40
TOKEN2 = "fdb_" + "b" * 40
BASE = "/api/v1/filamentdb"


def _h(csrf):
    return {"X-CSRF-Token": csrf}


# ─── Schlüssel ────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _isolated_key(tmp_path, monkeypatch):
    monkeypatch.setattr(app_secret, "DATA_DIR", tmp_path)
    monkeypatch.delenv("FILAMAN_ENC_KEY", raising=False)
    monkeypatch.setattr(client_mod, "_TRANSPORT", None)


def test_key_file_is_created_with_mode_600(tmp_path):
    token = app_secret.encrypt_app_secret("geheim")
    key_file = tmp_path / ".filaman_enc.key"
    assert key_file.is_file()
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    first_key = key_file.read_bytes()
    assert app_secret.decrypt_app_secret(token) == "geheim"
    app_secret.encrypt_app_secret("x")  # zweiter Aufruf lässt die Datei unberührt
    assert key_file.read_bytes() == first_key
    assert list(tmp_path.glob(".filaman_enc.tmp*")) == []


def test_env_key_takes_precedence_over_file(tmp_path, monkeypatch):
    file_token = app_secret.encrypt_app_secret("a")
    monkeypatch.setenv("FILAMAN_ENC_KEY", "env-key")
    env_token = app_secret.encrypt_app_secret("b")
    assert app_secret.decrypt_app_secret(env_token) == "b"
    with pytest.raises(app_secret.AppSecretError):
        app_secret.decrypt_app_secret(file_token)


def test_wrong_key_raises_app_secret_error(monkeypatch):
    monkeypatch.setenv("FILAMAN_ENC_KEY", "one")
    token = app_secret.encrypt_app_secret("a")
    monkeypatch.setenv("FILAMAN_ENC_KEY", "two")
    with pytest.raises(app_secret.AppSecretError):
        app_secret.decrypt_app_secret(token)


# ─── Fake FilaMan-DB ──────────────────────────────────────────────────────


class FakeDB:
    def __init__(self):
        self.requests: list[tuple[str, str, dict]] = []
        self.next_id = 100
        self.submissions: dict[int, dict] = {}
        self.matches: dict[str, list] = {}
        self.fail: dict[str, tuple[int, dict]] = {}
        self.materials = [{"id": 5, "key": "pla", "name": "PLA"}]
        self.profiles: dict[int, dict] = {}
        self.filaments: dict[int, dict] = {}
        self.dead_filaments: set[int] = set()
        self.manufacturers: dict[int, dict] = {}
        self.dead_manufacturers: set[int] = set()

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1")
        body = json.loads(request.content) if request.content else {}
        self.requests.append((request.method, path, body))
        key = f"{request.method} {path}"
        if key in self.fail:
            code, detail = self.fail[key]
            return httpx.Response(code, json={"detail": detail})
        auth = request.headers.get("authorization")
        if path == "/token/whoami":
            if auth not in (f"Bearer {TOKEN}", f"Bearer {TOKEN2}"):
                return httpx.Response(401, json={"detail": {"code": "invalid_token", "message": "no"}})
            name = "Maker" if auth == f"Bearer {TOKEN}" else "Second"
            return httpx.Response(200, json={"user_id": 1, "display_name": name, "scopes": ["contribute", "rate"]})
        if path == "/materials":
            return httpx.Response(200, json={"items": self.materials})
        if path == "/contribute/check":
            return httpx.Response(200, json={"matches": self.matches.get(body["type"], [])})
        if path == "/contribute" and request.method == "POST":
            self.next_id += 1
            if body["type"] == "print_profile":
                self.profiles[self.next_id] = body["data"]
                return httpx.Response(201, json={"print_profile_id": self.next_id, "status": "published"})
            self.submissions[self.next_id] = {
                "submission_id": self.next_id,
                "type": body["type"],
                "status": "pending",
                "entity_id": None,
                "body": body,
            }
            return httpx.Response(201, json={"submission_id": self.next_id, "status": "pending"})
        if path == "/me/submissions":
            ids = [int(i) for i in request.url.params["ids"].split(",")]
            return httpx.Response(
                200,
                json=[{k: v for k, v in self.submissions[i].items() if k != "body"} for i in ids],
            )
        if path.startswith("/print-profiles/") and request.method == "PUT" and not path.endswith("rating"):
            self.profiles[int(path.rsplit("/", 1)[1])] = body
            return httpx.Response(200, json={})
        if path.endswith("/rating"):
            return httpx.Response(200, json={"rating_avg": 4.5, "rating_count": 2, "my_rating": body["stars"]})
        if path.startswith("/offers/") and path.endswith("/report"):
            return httpx.Response(201, json={"ok": True})
        if path.endswith("/offers") and request.method == "GET":
            return httpx.Response(200, json={"offers": [{"id": 7, "url": "https://s.example/a", "shop_name": "S", "status": "active", "prices": []}]})
        if path.endswith("/offers") and request.method == "POST":
            return httpx.Response(201, json={"id": 8, **body, "shop_name": "S", "status": "active", "prices": []})
        if path.endswith("/report"):
            return httpx.Response(201, json={})
        if path.startswith("/print-profiles/") and request.method == "GET":
            return httpx.Response(200, json=self.profiles[int(path.rsplit("/", 1)[1])])
        if path.startswith("/filaments/") and request.method == "GET":
            fid = int(path.rsplit("/", 1)[1])
            if fid not in self.dead_filaments:
                return httpx.Response(200, json=self.filaments.get(fid, {}))
        if path.startswith("/manufacturers/") and request.method == "GET":
            mid = int(path.rsplit("/", 1)[1])
            if mid not in self.dead_manufacturers:
                return httpx.Response(200, json=self.manufacturers.get(mid, {}))
        if path == "/print-profiles":
            return httpx.Response(200, json={"items": [{"id": 1, "is_own": bool(auth)}], "total": 1})
        return httpx.Response(404, json={"detail": {"code": "not_found", "message": path}})

    def sent(self, method, path):
        return [b for m, p, b in self.requests if (m, p) == (method, path)]

    def approve(self, submission_id, entity_id):
        self.submissions[submission_id]["status"] = "approved"
        self.submissions[submission_id]["entity_id"] = entity_id


@pytest.fixture
def fake_db(monkeypatch):
    fake = FakeDB()
    monkeypatch.setattr(client_mod, "_TRANSPORT", httpx.MockTransport(fake.handler))
    return fake


@pytest_asyncio.fixture
async def entities(db_session):
    mfr = Manufacturer(name="Acme")
    db_session.add(mfr)
    await db_session.flush()
    color = Color(name="Rot", hex_code="#FF0000")
    fil = Filament(
        manufacturer_id=mfr.id,
        designation="Acme PLA Rot",
        material_type="PLA",
        diameter_mm=1.75,
        price=24.9,
        shop_url="https://shop.example/x",
        extruder_temp_range_c={"min": 190, "max": 230},
        bed_temp_range_c={"min": 60, "max": 60},
        drying_temp_c=45,
        manufacturer_sku="SKU1",
    )
    printer = Printer(
        name="Mein Drucker",
        driver_key="x",
        printer_manufacturer="Bambu Lab",
        printer_model="X1C",
        nozzle_diameter_mm=0.4,
    )
    db_session.add_all([color, fil, printer])
    await db_session.flush()
    db_session.add(FilamentColor(filament_id=fil.id, color_id=color.id, position=1))
    profile = FilamentPrinterProfile(
        filament_id=fil.id,
        printer_id=printer.id,
        profile_name="Standard",
        printer_manufacturer="Bambu Lab",
        printer_model="X1C",
        nozzle_diameter_mm=0.4,
        nozzle_temp_c=215,
        bed_temp_c=60,
        build_plate="Textured PEI",
        material_notes="läuft gut",
    )
    db_session.add(profile)
    await db_session.commit()
    return {"mfr": mfr, "fil": fil, "printer": printer, "profile": profile}


async def _save_token(client, csrf):
    resp = await client.put(f"{BASE}/token", json={"token": TOKEN}, headers=_h(csrf))
    assert resp.status_code == 200, resp.text
    return resp


async def _submit(client, csrf, type_, local_id, **extra):
    return await client.post(
        f"{BASE}/contributions/submit",
        json={"type": type_, "local_id": local_id, **extra},
        headers=_h(csrf),
    )


# ─── Token ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_token_set_never_returned_and_testable(auth_client, fake_db, db_session):
    client, csrf = auth_client
    resp = await _save_token(client, csrf)
    assert resp.json() == {"saved": True, "display_name": "Maker", "scopes": ["contribute", "rate"]}
    assert TOKEN not in resp.text

    status = await client.get(f"{BASE}/token")
    assert status.json()["saved"] is True and TOKEN not in status.text
    from app.models import User

    stored = (await db_session.scalar(select(User).where(User.is_superadmin.is_(True)))).filamentdb_token_enc
    assert stored and TOKEN not in stored  # verschlüsselt

    assert (await client.post(f"{BASE}/token/test", headers=_h(csrf))).json()["display_name"] == "Maker"

    removed = await client.delete(f"{BASE}/token", headers=_h(csrf))
    assert removed.json() == {"saved": False, "display_name": None, "scopes": None}
    again = await client.post(f"{BASE}/token/test", headers=_h(csrf))
    assert again.status_code == 400 and again.json()["detail"]["code"] == "filamentdb_token_missing"


@pytest.mark.asyncio
async def test_token_is_stored_per_user(auth_client, normal_user, fake_db, db_session):
    from app.models import User

    client, csrf = auth_client
    await _save_token(client, csrf)
    admin_status = (await client.get(f"{BASE}/contributions/status")).json()
    assert admin_status["token_saved"] is True

    # User B (Rolle user): sieht den Token von A nicht und hat einen eigenen.
    client_b, csrf_b = await _create_session(client, db_session, normal_user.id)
    assert (await client_b.get(f"{BASE}/token")).json()["saved"] is False
    assert (await client_b.get(f"{BASE}/contributions/status")).json()["token_saved"] is False
    ref = {"type": "manufacturer", "local_id": 1}
    miss = await client_b.post(f"{BASE}/contributions/preview", json=ref, headers=_h(csrf_b))
    assert miss.status_code == 400 and miss.json()["detail"]["code"] == "filamentdb_token_missing"
    miss = await client_b.post(f"{BASE}/token/test", headers=_h(csrf_b))
    assert miss.json()["detail"]["code"] == "filamentdb_token_missing"

    put = await client_b.put(f"{BASE}/token", json={"token": TOKEN2}, headers=_h(csrf_b))
    assert put.status_code == 200 and put.json()["display_name"] == "Second"
    assert (await client_b.get(f"{BASE}/token")).json()["display_name"] == "Second"

    # A bleibt unberührt.
    client_a, _ = await _create_session(client, db_session, (
        await db_session.scalar(select(User).where(User.is_superadmin.is_(True)))
    ).id)
    assert (await client_a.get(f"{BASE}/token")).json()["display_name"] == "Maker"
    users = {u.email: u for u in (await db_session.scalars(select(User))).all()}
    assert users["test-user@example.com"].filamentdb_token_enc != users["test-admin@example.com"].filamentdb_token_enc


@pytest.mark.asyncio
async def test_submit_uses_callers_token_and_list_is_scoped(
    auth_client, normal_user, fake_db, entities, db_session, monkeypatch
):
    from app.models import User

    client, csrf = auth_client
    seen: list[str | None] = []
    orig = fake_db.handler

    def spy(request):
        seen.append(request.headers.get("authorization"))
        return orig(request)

    monkeypatch.setattr(client_mod, "_TRANSPORT", httpx.MockTransport(spy))
    await _save_token(client, csrf)
    sent_a = await _submit(client, csrf, "manufacturer", entities["mfr"].id)
    assert sent_a.status_code == 200
    assert f"Bearer {TOKEN}" in seen and f"Bearer {TOKEN2}" not in seen

    client_b, csrf_b = await _create_session(client, db_session, normal_user.id)
    await client_b.put(f"{BASE}/token", json={"token": TOKEN2}, headers=_h(csrf_b))
    # Fremde, noch offene Einreichung ist für B nicht sichtbar.
    assert (await client_b.get(f"{BASE}/contributions")).json()["items"] == []
    seen.clear()
    # Offene Einreichung von A (mit Token): B darf sie nicht übernehmen.
    blocked = await _submit(client_b, csrf_b, "manufacturer", entities["mfr"].id)
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["code"] == "already_submitted"
    assert len(fake_db.sent("POST", "/contribute")) == 1
    # Hat A keinen Token mehr, kann A sie nicht mehr verfolgen: B darf neu einreichen.
    owner = await db_session.get(User, sent_a.json()["created_by"])
    owner.filamentdb_token_enc = None
    await db_session.commit()
    seen.clear()
    resent = await _submit(client_b, csrf_b, "manufacturer", entities["mfr"].id)
    assert resent.status_code == 200, resent.text
    assert set(seen) == {f"Bearer {TOKEN2}"}
    # Neue Einreichung unter dem Konto von B.
    assert resent.json()["created_by"] == normal_user.id
    assert resent.json()["remote_submission_id"] != sent_a.json()["remote_submission_id"]
    assert len(fake_db.sent("POST", "/contribute")) == 2
    assert len((await client_b.get(f"{BASE}/contributions")).json()["items"]) == 1


@pytest.mark.asyncio
async def test_refresh_skips_users_without_token(auth_client, normal_user, fake_db, entities, db_session):
    from app.services import filamentdb_contribution_service as svc

    client, csrf = auth_client
    await _save_token(client, csrf)
    resp = await _submit(client, csrf, "manufacturer", entities["mfr"].id)
    sub_id = resp.json()["remote_submission_id"]
    # Beitrag eines Users ohne Token (oder mit nicht entschlüsselbarem Token).
    other = FilamentDBContribution(
        entity_type="filament", local_id=entities["fil"].id, status="pending",
        remote_submission_id=999, created_by=normal_user.id,
    )
    db_session.add(other)
    await db_session.commit()
    fake_db.approve(sub_id, 42)

    await svc.refresh(db_session, None)
    await db_session.refresh(other)
    assert other.status == "pending" and other.last_checked_at is None
    mine = await db_session.scalar(
        select(FilamentDBContribution).where(FilamentDBContribution.entity_type == "manufacturer")
    )
    assert mine.status == "approved"
    asked = [b for m, p, b in fake_db.requests if p == "/me/submissions"]
    assert len(asked) == 1


@pytest.mark.asyncio
async def test_admin_sees_all_contributions_with_sender(
    auth_client, normal_user, fake_db, entities, db_session
):
    client, csrf = auth_client
    db_session.add(
        FilamentDBContribution(
            entity_type="filament", local_id=entities["fil"].id, status="pending",
            remote_submission_id=5, created_by=normal_user.id,
        )
    )
    await db_session.commit()
    items = (await client.get(f"{BASE}/contributions")).json()["items"]
    assert len(items) == 1 and items[0]["created_by_name"] == "Test User"
    assert (await client.get(f"{BASE}/contributions")).json()["all_users"] is True
    client_b, _ = await _create_session(client, db_session, normal_user.id)
    own = (await client_b.get(f"{BASE}/contributions")).json()
    assert own["all_users"] is False and len(own["items"]) == 1


@pytest.mark.asyncio
async def test_api_key_principal_without_user_cannot_manage_token(auth_client, fake_db, monkeypatch):
    from types import SimpleNamespace

    from app.api.v1 import filamentdb_contributions as mod

    with pytest.raises(Exception) as exc:
        await mod._own_user(None, SimpleNamespace(user_id=None))
    assert exc.value.detail["code"] == "filamentdb_token_user_required"


@pytest.mark.asyncio
async def test_invalid_token_is_not_401(auth_client, fake_db):
    client, csrf = auth_client
    resp = await client.put(f"{BASE}/token", json={"token": "fdb_wrong-token"}, headers=_h(csrf))
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "filamentdb_token_invalid"


@pytest.mark.asyncio
async def test_undecryptable_token_asks_for_reentry(auth_client, fake_db, monkeypatch):
    client, csrf = auth_client
    await _save_token(client, csrf)
    monkeypatch.setenv("FILAMAN_ENC_KEY", "anderer-schluessel")
    resp = await client.post(f"{BASE}/token/test", headers=_h(csrf))
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "filamentdb_token_undecryptable"


@pytest.mark.asyncio
async def test_token_endpoints_need_contribute_permission(viewer_auth_client, fake_db):  # noqa: F811
    client, csrf = viewer_auth_client
    assert (await client.get(f"{BASE}/token")).status_code == 403
    assert (await client.put(f"{BASE}/token", json={"token": TOKEN}, headers=_h(csrf))).status_code == 403
    assert (await client.delete(f"{BASE}/token", headers=_h(csrf))).status_code == 403


# ─── Rechte ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_viewer_cannot_contribute_rate_report_or_import(viewer_auth_client, fake_db, entities):  # noqa: F811
    client, csrf = viewer_auth_client
    ref = {"type": "manufacturer", "local_id": entities["mfr"].id}
    calls = [
        client.post(f"{BASE}/contributions/preview", json=ref, headers=_h(csrf)),
        client.post(f"{BASE}/contributions/submit", json=ref, headers=_h(csrf)),
        client.post(f"{BASE}/contributions/refresh", headers=_h(csrf)),
        client.put(f"{BASE}/print-profiles/1/rating", json={"stars": 5}, headers=_h(csrf)),
        client.post(f"{BASE}/print-profiles/1/report", json={"reason": "x"}, headers=_h(csrf)),
        client.post(
            f"{BASE}/filaments/9/offers",
            json={"url": "https://s.example/a", "price": 1, "currency": "EUR"},
            headers=_h(csrf),
        ),
        client.post(f"{BASE}/offers/7/report", json={"reason": "dead_link"}, headers=_h(csrf)),
        client.post(
            f"{BASE}/print-profiles/1/import",
            json={"filament_id": entities["fil"].id, "printer_id": entities["printer"].id},
            headers=_h(csrf),
        ),
    ]
    for call in calls:
        assert (await call).status_code == 403
    # Lesen bleibt offen
    assert (await client.get(f"{BASE}/contributions")).status_code == 200
    assert (await client.get(f"{BASE}/contributions/status")).status_code == 200
    assert fake_db.requests == []


def test_user_role_holds_contribute_permission():
    from app.core.seeds import ADMIN_PERMISSIONS, USER_PERMISSIONS, VIEWER_PERMISSIONS

    assert "filamentdb:contribute" in USER_PERMISSIONS
    assert "filamentdb:contribute" in ADMIN_PERMISSIONS
    assert "filamentdb:contribute" not in VIEWER_PERMISSIONS


@pytest.mark.asyncio
async def test_user_role_can_manage_own_token(normal_user, client, fake_db, db_session):
    cl, csrf = await _create_session(client, db_session, normal_user.id)
    assert (await cl.get(f"{BASE}/token")).status_code == 200
    assert (await cl.put(f"{BASE}/token", json={"token": TOKEN}, headers=_h(csrf))).status_code == 200


# ─── Vorschau ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_preview_contains_no_spool_or_private_data(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    status = SpoolStatus(key="new-contrib", label="New")
    db_session.add(status)
    await db_session.flush()
    db_session.add(
        Spool(
            filament_id=entities["fil"].id,
            status_id=status.id,
            lot_number="LOT-PRIVAT",
            purchase_price=19.5,
            initial_total_weight_g=1234,
        )
    )
    await db_session.commit()

    entities["mfr"].custom_fields = {"filamentdb_id": 7}
    await db_session.commit()
    fake_db.matches["filament"] = [{"type": "filament", "id": 9, "label": "Acme PLA Rot", "score": 0.9}]
    resp = await client.post(
        f"{BASE}/contributions/preview",
        json={"type": "filament", "local_id": entities["fil"].id},
        headers=_h(csrf),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["mode"] == "create" and body["blockers"] == [] and body["dependencies"] == []
    assert body["matches"][0]["id"] == 9
    payload = body["payload"]
    assert payload["manufacturer_id"] == 7 and payload["material_id"] == 5
    assert body["display"]["manufacturer_id"] == entities["mfr"].name
    assert body["display"]["material_id"] == entities["fil"].material_type
    assert payload["temp_nozzle_min"] == 190 and payload["temp_bed"] == 60
    assert payload["hex_color"] == "#ff0000" and payload["colors"][0]["color_name"] == "Rot"
    flat = json.dumps(payload).lower()
    for forbidden in ("price", "shop", "24.9", "19.5", "spool", "location", "lot", "privat", "1234"):
        assert forbidden not in flat
    assert "id" not in payload and "filament_id" not in payload
    # der Vorab-Check bekam genau diesen Payload
    assert fake_db.sent("POST", "/contribute/check")[0]["data"] == payload


@pytest.mark.asyncio
async def test_preview_blocks_filament_values_outside_db_limits(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    entities["mfr"].custom_fields = {"filamentdb_id": 7}
    entities["fil"].bed_temp_range_c = {"min": 250, "max": 250}
    await db_session.commit()
    resp = await client.post(
        f"{BASE}/contributions/preview",
        json={"type": "filament", "local_id": entities["fil"].id},
        headers=_h(csrf),
    )
    assert resp.status_code == 200, resp.text
    blockers = [b for b in resp.json()["blockers"] if b["code"] == "implausible_value"]
    assert blockers == [
        {"code": "implausible_value", "message": "temp_bed must be between 0 and 200", "field": "temp_bed", "min": 0, "max": 200}
    ]


def test_db_validation_error_carries_field_and_limit():
    import httpx

    from app.services.filamentdb_contrib_client import _error_from_response

    resp = httpx.Response(
        422,
        json={"detail": [{"type": "less_than_equal", "loc": ["body", "data", "temp_bed"], "msg": "Input should be less than or equal to 200", "ctx": {"le": 200}}]},
    )
    err = _error_from_response(resp)
    assert err.code == "validation_error"
    assert err.extra == {"field": "temp_bed", "max": 200}


@pytest.mark.asyncio
async def test_preview_reports_dependencies_and_blockers(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    entities["profile"].printer_model = None
    entities["profile"].nozzle_temp_c = 900
    await db_session.commit()
    resp = await client.post(
        f"{BASE}/contributions/preview",
        json={"type": "print_profile", "local_id": entities["profile"].id},
        headers=_h(csrf),
    )
    body = resp.json()
    codes = {b["code"] for b in body["blockers"]}
    assert {"printer_model_missing", "implausible_value"} <= codes
    assert [d["type"] for d in body["dependencies"]] == ["filament"]
    assert body["matches"] == []


@pytest.mark.asyncio
async def test_unknown_material_proposes_new_material(auth_client, fake_db, entities):
    client, csrf = auth_client
    await _save_token(client, csrf)
    fake_db.materials = []
    resp = await client.post(
        f"{BASE}/contributions/preview",
        json={"type": "filament", "local_id": entities["fil"].id},
        headers=_h(csrf),
    )
    body = resp.json()
    assert not [b for b in body["blockers"] if b["code"].startswith("material")]
    assert body["payload"]["new_material"] == {"name": entities["fil"].material_type.strip()}
    assert "material_id" not in body["payload"]
    assert body["display"]["new_material"] == entities["fil"].material_type


@pytest.mark.asyncio
async def test_empty_material_blocks_filament(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    fake_db.materials = []
    entities["fil"].material_type = ""
    await db_session.commit()
    resp = await client.post(
        f"{BASE}/contributions/preview",
        json={"type": "filament", "local_id": entities["fil"].id},
        headers=_h(csrf),
    )
    assert resp.json()["blockers"][0]["code"] == "material_missing"


# ─── Einreichen, Verknüpfen, Abhängigkeiten ───────────────────────────────


@pytest.mark.asyncio
async def test_submit_manufacturer_then_refresh_links_it(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    shown = [{"type": "manufacturer", "id": 3, "score": 0.7}]
    resp = await _submit(client, csrf, "manufacturer", entities["mfr"].id, shown_matches=shown)
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "pending"
    sent = fake_db.sent("POST", "/contribute")[0]
    assert sent["type"] == "manufacturer" and sent["data"] == {"name": "Acme"}
    assert sent["shown_matches"] == shown and sent["entity_id"] is None

    sub_id = resp.json()["remote_submission_id"]
    fake_db.approve(sub_id, 42)
    listed = (await client.post(f"{BASE}/contributions/refresh", headers=_h(csrf))).json()["items"]
    assert listed[0]["status"] == "approved" and listed[0]["remote_entity_id"] == 42
    await db_session.refresh(entities["mfr"])
    assert entities["mfr"].custom_fields["filamentdb_id"] == 42


@pytest.mark.asyncio
async def test_link_sends_nothing_and_sets_local_ids(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    fake_db.matches = {
        "manufacturer": [{"id": 11, "score": 0.8}],
        "filament": [{"id": 12, "score": 0.8}],
        "printer_model": [{"id": 13, "score": 0.8}],
    }
    for type_, local, match in (
        ("manufacturer", entities["mfr"].id, 11),
        ("filament", entities["fil"].id, 12),
        ("printer_model", entities["printer"].id, 13),
    ):
        resp = await _submit(client, csrf, type_, local, action="link", match_id=match)
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "linked" and resp.json()["remote_entity_id"] == match
    assert fake_db.sent("POST", "/contribute") == []
    for obj in entities.values():
        await db_session.refresh(obj)
    assert entities["mfr"].custom_fields["filamentdb_id"] == 11
    assert entities["fil"].custom_fields["filamentdb_id"] == 12
    assert entities["printer"].filamentdb_printer_model_id == 13

    missing = await _submit(client, csrf, "filament", entities["fil"].id, action="link")
    assert missing.status_code == 422


@pytest.mark.asyncio
async def test_link_rejects_match_id_not_proposed_by_db(auth_client, fake_db, entities):
    client, csrf = auth_client
    await _save_token(client, csrf)
    fake_db.matches = {"manufacturer": [{"id": 11, "score": 0.8}]}
    bad = await _submit(client, csrf, "manufacturer", entities["mfr"].id, action="link", match_id=999)
    assert bad.status_code == 400 and bad.json()["detail"]["code"] == "filamentdb_match_invalid"


@pytest.mark.asyncio
async def test_link_needs_update_permission_of_target(normal_user, client, fake_db, entities, db_session):
    cl, csrf = await _create_session(client, db_session, normal_user.id)
    await cl.put(f"{BASE}/token", json={"token": TOKEN}, headers=_h(csrf))
    fake_db.matches = {"manufacturer": [{"id": 11, "score": 0.8}]}
    for type_, local in (
        ("manufacturer", entities["mfr"].id),
        ("filament", entities["fil"].id),
        ("print_profile", entities["profile"].id),
        ("printer_model", entities["printer"].id),
    ):
        resp = await _submit(cl, csrf, type_, local, action="link", match_id=11)
        assert resp.status_code == 403, (type_, resp.text)
    await db_session.refresh(entities["mfr"])
    assert "filamentdb_id" not in (entities["mfr"].custom_fields or {})


@pytest.mark.asyncio
async def test_filament_waits_for_manufacturer_and_is_sent_after_approval(
    auth_client, fake_db, entities, db_session
):
    client, csrf = auth_client
    await _save_token(client, csrf)
    resp = await _submit(client, csrf, "filament", entities["fil"].id)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "waiting"
    assert body["depends_on"]["entity_type"] == "manufacturer"
    assert [b["type"] for b in fake_db.sent("POST", "/contribute")] == ["manufacturer"]

    mfr_sub = fake_db.sent("POST", "/contribute")  # nur der Hersteller ging raus
    assert len(mfr_sub) == 1
    fake_db.approve(max(fake_db.submissions), 77)
    items = (await client.post(f"{BASE}/contributions/refresh", headers=_h(csrf))).json()["items"]
    by_type = {i["entity_type"]: i for i in items}
    assert by_type["manufacturer"]["status"] == "approved"
    assert by_type["filament"]["status"] == "pending"
    filament_post = fake_db.sent("POST", "/contribute")[1]
    assert filament_post["type"] == "filament" and filament_post["data"]["manufacturer_id"] == 77


@pytest.mark.asyncio
async def test_existing_manufacturer_in_db_is_linked_not_resubmitted(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    fake_db.matches["manufacturer"] = [{"type": "manufacturer", "id": 8, "label": "Acme", "score": 1.0}]
    resp = await _submit(client, csrf, "filament", entities["fil"].id)
    assert resp.json()["status"] == "pending"  # Hersteller verknüpft, Filament direkt raus
    types = [b["type"] for b in fake_db.sent("POST", "/contribute")]
    assert types == ["filament"]
    await db_session.refresh(entities["mfr"])
    assert entities["mfr"].custom_fields["filamentdb_id"] == 8


@pytest.mark.asyncio
async def test_profile_waits_for_filament_and_printer_model_then_publishes(
    auth_client, fake_db, entities, db_session
):
    client, csrf = auth_client
    await _save_token(client, csrf)
    entities["mfr"].custom_fields = {"filamentdb_id": 7}
    await db_session.commit()

    resp = await _submit(client, csrf, "print_profile", entities["profile"].id)
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "waiting"
    assert resp.json()["depends_on"]["entity_type"] == "filament"
    assert sorted(b["type"] for b in fake_db.sent("POST", "/contribute")) == ["filament", "printer_model"]

    for sub_id, entity in zip(sorted(fake_db.submissions), (50, 60)):
        fake_db.approve(sub_id, entity)
    items = (await client.post(f"{BASE}/contributions/refresh", headers=_h(csrf))).json()["items"]
    by_type = {i["entity_type"]: i for i in items}
    assert by_type["print_profile"]["status"] == "published"
    assert by_type["print_profile"]["remote_entity_id"] is not None
    posted = fake_db.sent("POST", "/contribute")[-1]
    assert posted["type"] == "print_profile"
    data = posted["data"]
    assert data["filament_id"] == 50 and data["printer_model_id"] == 60
    assert data["build_plate"] == "Textured PEI" and data["nozzle_diameter_mm"] == 0.4
    assert "profile_name" not in data and "printer_id" not in data and "is_default_for_printer" not in data


@pytest.mark.asyncio
async def test_published_profile_is_updated_with_put_not_duplicated(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    entities["mfr"].custom_fields = {"filamentdb_id": 7}
    entities["fil"].custom_fields = {"filamentdb_id": 9}
    entities["profile"].filamentdb_printer_model_id = 3
    await db_session.commit()

    first = await _submit(client, csrf, "print_profile", entities["profile"].id)
    assert first.json()["status"] == "published"
    remote_id = first.json()["remote_entity_id"]

    entities["profile"].nozzle_temp_c = 220
    await db_session.commit()
    second = await _submit(client, csrf, "print_profile", entities["profile"].id)
    assert second.json()["status"] == "published"
    assert len(fake_db.sent("POST", "/contribute")) == 1
    assert fake_db.sent("PUT", f"/print-profiles/{remote_id}")[0]["nozzle_temp_c"] == 220
    rows = (await db_session.scalars(select(FilamentDBContribution))).all()
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_linked_filament_sends_base_values_as_edit(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    entities["fil"].custom_fields = {"filamentdb_id": 9}
    await db_session.commit()
    resp = await _submit(client, csrf, "filament", entities["fil"].id)
    assert resp.json()["status"] == "pending"
    sent = fake_db.sent("POST", "/contribute")[0]
    assert sent["entity_id"] == 9 and sent["type"] == "filament"
    assert set(sent["data"]) <= {
        "density_g_cm3", "temp_nozzle_min", "temp_nozzle_max", "temp_bed", "fan_speed_min",
        "fan_speed_max", "chamber_temp", "max_volumetric_speed", "flow_ratio", "k_value",
        "softening_temp", "dry_temp", "dry_time_hours",
        # Name/SKU/Farbe werden mitgesendet, weil der (leere) DB-Eintrag davon abweicht
        "designation", "sku", "colors", "hex_color", "color_name", "color_mode", "multi_color_style",
    }
    assert sent["data"]["dry_temp"] == 45
    assert sent["data"]["designation"] == "Acme PLA Rot" and sent["data"]["sku"] == "SKU1"
    assert sent["data"]["colors"][0]["hex_code"] == "#ff0000"
    assert fake_db.sent("POST", "/contribute/check") == []


@pytest.mark.asyncio
async def test_rejected_dependency_turns_waiting_profile_into_error(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    entities["profile"].filamentdb_printer_model_id = 3
    entities["mfr"].custom_fields = {"filamentdb_id": 7}
    await db_session.commit()
    await _submit(client, csrf, "print_profile", entities["profile"].id)
    sub = next(iter(fake_db.submissions))
    fake_db.submissions[sub]["status"] = "rejected"
    items = (await client.post(f"{BASE}/contributions/refresh", headers=_h(csrf))).json()["items"]
    by_type = {i["entity_type"]: i for i in items}
    assert by_type["filament"]["status"] == "rejected"
    assert by_type["print_profile"]["status"] == "error"


# ─── Fehlercodes ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_error_codes_reach_the_ui(auth_client, fake_db, entities):
    client, csrf = auth_client
    await _save_token(client, csrf)
    ref = entities["mfr"].id

    fake_db.fail["POST /contribute"] = (429, {"code": "daily_limit_reached", "message": "limit"})
    resp = await _submit(client, csrf, "manufacturer", ref)
    assert resp.status_code == 429 and resp.json()["detail"]["code"] == "daily_limit_reached"

    fake_db.fail["POST /contribute"] = (
        422,
        {"code": "implausible_value", "message": "bad", "field": "nozzle_temp_c", "min": 150, "max": 500},
    )
    resp = await _submit(client, csrf, "manufacturer", ref)
    detail = resp.json()["detail"]
    assert resp.status_code == 422 and detail["field"] == "nozzle_temp_c" and detail["max"] == 500

    fake_db.fail["POST /contribute"] = (401, {"code": "invalid_token", "message": "x"})
    resp = await _submit(client, csrf, "manufacturer", ref)
    assert resp.status_code == 400 and resp.json()["detail"]["code"] == "filamentdb_token_invalid"

    def unreachable(request):
        raise httpx.ConnectError("down")

    client_mod._TRANSPORT = httpx.MockTransport(unreachable)
    resp = await _submit(client, csrf, "manufacturer", ref)
    assert resp.status_code == 502 and resp.json()["detail"]["code"] == "filamentdb_unreachable"


@pytest.mark.asyncio
async def test_local_validation_stops_before_sending(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    entities["profile"].retraction_mm = 99
    entities["fil"].custom_fields = {"filamentdb_id": 9}
    entities["profile"].filamentdb_printer_model_id = 3
    await db_session.commit()
    resp = await _submit(client, csrf, "print_profile", entities["profile"].id)
    assert resp.status_code == 422
    assert resp.json()["detail"]["field"] == "retraction_mm"
    assert fake_db.sent("POST", "/contribute") == []


@pytest.mark.asyncio
async def test_submit_without_token(auth_client, fake_db, entities):
    client, csrf = auth_client
    resp = await _submit(client, csrf, "manufacturer", entities["mfr"].id)
    assert resp.status_code == 400 and resp.json()["detail"]["code"] == "filamentdb_token_missing"


# ─── Community-Profile ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_search_profiles_proxy_adds_is_own_only_with_token(auth_client, fake_db):
    client, csrf = auth_client
    url = f"{BASE}/print-profiles?filament_id=9&printer_model_id=3&nozzle_diameter_mm=0.4"
    assert (await client.get(url)).json()["items"][0]["is_own"] is False
    await _save_token(client, csrf)
    assert (await client.get(url)).json()["items"][0]["is_own"] is True
    sent = [r for r in fake_db.requests if r[1] == "/print-profiles"]
    assert sent  # Parameter wurden durchgereicht


@pytest.mark.asyncio
async def test_rate_and_report_use_token(auth_client, fake_db):
    client, csrf = auth_client
    await _save_token(client, csrf)
    rated = await client.put(f"{BASE}/print-profiles/4/rating", json={"stars": 5}, headers=_h(csrf))
    assert rated.json()["my_rating"] == 5
    bad = await client.put(f"{BASE}/print-profiles/4/rating", json={"stars": 6}, headers=_h(csrf))
    assert bad.status_code == 422
    fake_db.fail["PUT /print-profiles/4/rating"] = (403, {"code": "own_profile", "message": "own"})
    own = await client.put(f"{BASE}/print-profiles/4/rating", json={"stars": 5}, headers=_h(csrf))
    assert own.status_code == 403 and own.json()["detail"]["code"] == "own_profile"
    reported = await client.post(f"{BASE}/print-profiles/4/report", json={"reason": "Unsinn"}, headers=_h(csrf))
    assert reported.status_code == 201
    assert fake_db.sent("POST", "/print-profiles/4/report")[0] == {"reason": "Unsinn"}


@pytest.mark.asyncio
async def test_import_community_profile_creates_local_profile(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    fake_db.profiles[5] = {
        "id": 5,
        "author_display_name": "Maker",
        "nozzle_diameter_mm": 0.4,
        "nozzle_temp_c": 215.0,
        "bed_temp_c": 60,
        "pressure_advance_k": 0.04,
        "build_plate": "Smooth",
        "material_notes": "Danke",
        "rating_avg": 4.5,
    }
    resp = await client.post(
        f"{BASE}/print-profiles/5/import",
        json={"filament_id": entities["fil"].id, "printer_id": entities["printer"].id},
        headers=_h(csrf),
    )
    assert resp.status_code == 201, resp.text
    created = await db_session.get(FilamentPrinterProfile, resp.json()["id"])
    assert created.nozzle_temp_c == 215 and created.build_plate == "Smooth"
    assert created.profile_name == "Maker (FilaMan-DB)"
    row = await db_session.scalar(
        select(FilamentDBContribution).where(FilamentDBContribution.local_id == created.id)
    )
    assert row.status == "linked" and row.remote_entity_id == 5

    # Ein übernommenes Fremdprofil wird nicht per PUT überschrieben, sondern neu eingereicht.
    assert (created.printer_manufacturer, created.printer_model) == ("Bambu Lab", "X1C")
    entities["fil"].custom_fields = {"filamentdb_id": 9}
    created.filamentdb_printer_model_id = 3
    await db_session.commit()
    await _save_token(client, csrf)
    sent = await _submit(client, csrf, "print_profile", created.id)
    assert sent.json()["status"] == "published"
    assert fake_db.sent("PUT", "/print-profiles/5") == []
    assert len(fake_db.sent("POST", "/contribute")) == 1


@pytest.mark.asyncio
async def test_import_rejects_implausible_remote_values(auth_client, fake_db, entities):
    client, csrf = auth_client
    fake_db.profiles[6] = {"nozzle_temp_c": 900}
    resp = await client.post(
        f"{BASE}/print-profiles/6/import",
        json={"filament_id": entities["fil"].id, "printer_id": entities["printer"].id},
        headers=_h(csrf),
    )
    assert resp.status_code == 422 and resp.json()["detail"]["field"] == "nozzle_temp_c"


@pytest.mark.asyncio
async def test_status_endpoint(auth_client, fake_db):
    client, csrf = auth_client
    before = (await client.get(f"{BASE}/contributions/status")).json()
    assert before["token_saved"] is False
    await _save_token(client, csrf)
    after = (await client.get(f"{BASE}/contributions/status")).json()
    assert after["token_saved"] is True and after["display_name"] == "Maker"


@pytest.mark.asyncio
async def test_build_plate_in_profile_api(auth_client, entities):
    client, csrf = auth_client
    created = await client.post(
        f"/api/v1/filaments/{entities['fil'].id}/printer-profiles",
        json={"printer_id": entities["printer"].id, "profile_name": "BP", "build_plate": "Cool Plate"},
        headers=_h(csrf),
    )
    assert created.status_code == 201 and created.json()["build_plate"] == "Cool Plate"


# ─── changed / payload_hash ───────────────────────────────────────────────


async def _listed(client, type_, local_id):
    resp = await client.get(f"{BASE}/contributions", params={"entity_type": type_, "local_id": local_id})
    assert resp.status_code == 200, resp.text
    return resp.json()["items"][0]


@pytest.mark.asyncio
async def test_changed_flag_follows_local_values(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    resp = await _submit(client, csrf, "manufacturer", entities["mfr"].id)
    assert resp.status_code == 200, resp.text
    assert resp.json()["changed"] is False
    assert (await _listed(client, "manufacturer", entities["mfr"].id))["changed"] is False

    entities["mfr"].name = "Acme Renamed"
    await db_session.commit()
    assert (await _listed(client, "manufacturer", entities["mfr"].id))["changed"] is True


@pytest.mark.asyncio
async def test_link_sets_payload_hash(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    fake_db.matches = {"manufacturer": [{"id": 11, "score": 0.8}]}
    resp = await _submit(client, csrf, "manufacturer", entities["mfr"].id, action="link", match_id=11)
    assert resp.status_code == 200, resp.text
    row = await db_session.scalar(
        select(FilamentDBContribution).where(FilamentDBContribution.local_id == entities["mfr"].id)
    )
    assert row.payload_hash and len(row.payload_hash) == 64
    assert resp.json()["changed"] is False


@pytest.mark.asyncio
async def test_no_changes_reply_marks_row_in_sync(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    entities["fil"].custom_fields = {"filamentdb_id": 9}
    await db_session.commit()
    fake_db.fail["POST /contribute"] = (422, {"code": "no_changes", "message": "same"})
    resp = await _submit(client, csrf, "filament", entities["fil"].id)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["changed"] is False and body["no_changes"] is True
    assert body["status"] != "error" and body["last_error"] is None
    assert (await _listed(client, "filament", entities["fil"].id))["changed"] is False


@pytest.mark.asyncio
async def test_approval_without_local_change_stays_in_sync(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    resp = await _submit(client, csrf, "manufacturer", entities["mfr"].id)
    fake_db.approve(resp.json()["remote_submission_id"], 42)
    listed = (await client.post(f"{BASE}/contributions/refresh", headers=_h(csrf))).json()["items"]
    assert listed[0]["status"] == "approved" and listed[0]["changed"] is False


@pytest.mark.asyncio
async def test_approval_keeps_local_change_made_during_review(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    resp = await _submit(client, csrf, "manufacturer", entities["mfr"].id)
    entities["mfr"].name = "Acme Renamed"
    await db_session.commit()
    fake_db.approve(resp.json()["remote_submission_id"], 42)
    listed = (await client.post(f"{BASE}/contributions/refresh", headers=_h(csrf))).json()["items"]
    # Verknuepfte Hersteller sind als Update sendbar: der Hash zeigt die Aenderung waehrend der Pruefung.
    assert listed[0]["status"] == "approved" and listed[0]["changed"] is True


@pytest.mark.asyncio
async def test_resolve_material_id_pages_with_max_page_size(monkeypatch):
    from app.services import filamentdb_contribution_service as svc

    calls = []
    size = svc.FDB_MAX_PAGE_SIZE

    async def fake_request(method, path, params=None, **kwargs):
        calls.append(dict(params))
        if params["page"] == 1:
            return {"items": [{"id": i, "name": f"X{i}", "key": f"x{i}"} for i in range(size)], "total": size + 1}
        return {"items": [{"id": 999, "name": "PETG", "key": "petg"}], "total": size + 1}

    monkeypatch.setattr(svc, "fdb_request", fake_request)
    assert await svc._resolve_material_id("PETG") == 999
    assert [c["page"] for c in calls] == [1, 2]
    assert all(c["page_size"] <= 200 for c in calls)


@pytest.mark.asyncio
async def test_preview_blocker_carries_ids_for_links(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    entities["profile"].printer_manufacturer = None
    entities["profile"].printer_model = None
    await db_session.commit()
    resp = await client.post(
        f"{BASE}/contributions/preview",
        json={"type": "print_profile", "local_id": entities["profile"].id},
        headers=_h(csrf),
    )
    blocker = next(b for b in resp.json()["blockers"] if b["code"] == "printer_model_missing")
    assert blocker["profile_id"] == entities["profile"].id
    assert blocker["filament_id"] == entities["fil"].id
    assert blocker["printer_id"] == entities["printer"].id


@pytest.mark.asyncio
async def test_profile_model_link_applies_to_profiles_not_printers(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    fake_db.matches = {"printer_model": [{"id": 13, "score": 0.8}]}
    resp = await _submit(
        client, csrf, "printer_model", -entities["profile"].id, action="link", match_id=13
    )
    assert resp.status_code == 200, resp.text
    for obj in entities.values():
        await db_session.refresh(obj)
    assert entities["profile"].filamentdb_printer_model_id == 13
    # Profil-Link läuft unter filaments:update und darf keine Drucker ändern
    assert entities["printer"].filamentdb_printer_model_id is None


@pytest.mark.parametrize("name", ["eeff00", "#EEFF00", "ffe100", "abc", "#ABC", "11223344", " eeff00 "])
def test_hex_only_names_are_detected(name):
    from app.services.filamentdb_contribution_service import is_hex_only_name

    assert is_hex_only_name(name)


@pytest.mark.parametrize("name", ["Rot", "Yellow Fluorescent", "beef", "eeff0", "eeff000", "ggg", "", None, "Fade"])
def test_real_names_are_not_hex_only(name):
    from app.services.filamentdb_contribution_service import is_hex_only_name

    assert not is_hex_only_name(name)


@pytest.mark.asyncio
async def test_hex_only_color_names_are_not_sent(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    entities["mfr"].custom_fields = {"filamentdb_id": 7}
    entities["fil"].manufacturer_color_name = "eeff00"
    color = Color(name="eeff00", hex_code="#EEFF00")
    db_session.add(color)
    await db_session.flush()
    db_session.add(FilamentColor(filament_id=entities["fil"].id, color_id=color.id, position=2))
    await db_session.commit()
    resp = await client.post(
        f"{BASE}/contributions/preview",
        json={"type": "filament", "local_id": entities["fil"].id},
        headers=_h(csrf),
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()["payload"]
    assert "color_name" not in payload
    assert payload["colors"][0]["color_name"] == "Rot"
    assert payload["colors"][1] == {"hex_code": "#eeff00", "position": 2}


@pytest.mark.asyncio
async def test_import_same_community_profile_twice_is_409(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    fake_db.profiles[7] = {"id": 7, "nozzle_temp_c": 210}
    body = {"filament_id": entities["fil"].id, "printer_id": entities["printer"].id}
    first = await client.post(f"{BASE}/print-profiles/7/import", json=body, headers=_h(csrf))
    assert first.status_code == 201, first.text
    second = await client.post(f"{BASE}/print-profiles/7/import", json=body, headers=_h(csrf))
    assert second.status_code == 409
    assert second.json()["detail"]["code"] == "already_imported"

    # Wurde das lokale Profil gelöscht, ist die Übernahme wieder möglich.
    created = await db_session.get(FilamentPrinterProfile, first.json()["id"])
    await db_session.delete(created)
    await db_session.commit()
    third = await client.post(f"{BASE}/print-profiles/7/import", json=body, headers=_h(csrf))
    assert third.status_code == 201, third.text


@pytest.mark.asyncio
async def test_import_duplicate_flag_bypasses_409(auth_client, fake_db, entities):
    client, csrf = auth_client
    fake_db.profiles[7] = {"id": 7, "nozzle_temp_c": 210}
    body = {"filament_id": entities["fil"].id, "printer_id": entities["printer"].id}
    first = await client.post(f"{BASE}/print-profiles/7/import", json=body, headers=_h(csrf))
    assert first.status_code == 201, first.text
    dup = await client.post(f"{BASE}/print-profiles/7/import", json={**body, "duplicate": True}, headers=_h(csrf))
    assert dup.status_code == 201, dup.text
    assert dup.json()["id"] != first.json()["id"]


@pytest.mark.asyncio
async def test_search_profiles_reports_imported_printer_ids(auth_client, fake_db, entities):
    client, csrf = auth_client
    fake_db.profiles[1] = {"id": 1, "nozzle_temp_c": 210}
    url = f"{BASE}/print-profiles?filament_id=9&local_filament_id={entities['fil'].id}"
    assert "imported_printer_ids" not in (await client.get(f"{BASE}/print-profiles?filament_id=9")).json()["items"][0]
    assert (await client.get(url)).json()["items"][0]["imported_printer_ids"] == []
    body = {"filament_id": entities["fil"].id, "printer_id": entities["printer"].id}
    assert (await client.post(f"{BASE}/print-profiles/1/import", json=body, headers=_h(csrf))).status_code == 201
    assert (await client.get(url)).json()["items"][0]["imported_printer_ids"] == [entities["printer"].id]


@pytest.mark.asyncio
async def test_suggest_build_plate_submits_when_no_duplicate(auth_client, fake_db):
    client, csrf = auth_client
    await _save_token(client, csrf)
    resp = await client.post(f"{BASE}/build-plates/suggest", json={"name": " Textured PEI "}, headers=_h(csrf))
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"status": "submitted"}
    assert fake_db.sent("POST", "/contribute/check")[-1] == {
        "type": "build_plate",
        "data": {"name": "Textured PEI"},
    }
    sent = fake_db.sent("POST", "/contribute")
    assert len(sent) == 1 and sent[0]["type"] == "build_plate" and sent[0]["data"] == {"name": "Textured PEI"}


@pytest.mark.asyncio
async def test_suggest_build_plate_reports_strong_duplicate(auth_client, fake_db):
    client, csrf = auth_client
    await _save_token(client, csrf)
    fake_db.matches["build_plate"] = [{"type": "build_plate", "id": 4, "label": "Textured PEI", "score": 0.97}]
    resp = await client.post(f"{BASE}/build-plates/suggest", json={"name": "textured pei"}, headers=_h(csrf))
    assert resp.status_code == 200
    assert resp.json() == {"status": "duplicate", "match": {"id": 4, "name": "Textured PEI", "score": 0.97}}
    assert fake_db.sent("POST", "/contribute") == []

    fake_db.matches["build_plate"] = [{"type": "build_plate", "id": 5, "label": "Other", "score": 0.4}]
    weak = await client.post(f"{BASE}/build-plates/suggest", json={"name": "Glass"}, headers=_h(csrf))
    assert weak.json() == {"status": "submitted"}


@pytest.mark.asyncio
async def test_suggest_build_plate_validation_and_permission(auth_client, fake_db):
    client, csrf = auth_client
    await _save_token(client, csrf)
    for bad in ("", "x" * 101):
        resp = await client.post(f"{BASE}/build-plates/suggest", json={"name": bad}, headers=_h(csrf))
        assert resp.status_code == 422


@pytest.mark.asyncio
async def test_suggest_build_plate_needs_contribute_permission(viewer_auth_client, fake_db):  # noqa: F811
    viewer, viewer_csrf = viewer_auth_client
    denied = await viewer.post(f"{BASE}/build-plates/suggest", json={"name": "A"}, headers=_h(viewer_csrf))
    assert denied.status_code == 403


# ─── Massenabgleich ───────────────────────────────────────────────────────


async def _candidates(client, csrf, type_="manufacturer"):
    return await client.post(
        f"{BASE}/contributions/bulk-candidates", json={"type": type_}, headers=_h(csrf)
    )


async def _bulk(client, csrf, type_="manufacturer", ids=None, **extra):
    if ids is None:
        ids = (await _candidates(client, csrf, type_)).json()["ids"] or [999999]
    return await client.post(
        f"{BASE}/contributions/bulk-check",
        json={"type": type_, "ids": ids, **extra},
        headers=_h(csrf),
    )


@pytest.mark.asyncio
async def test_bulk_check_categories_and_sorting(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    linked_already = Manufacturer(name="Schon da", custom_fields={"filamentdb_id": 9})
    broken = Manufacturer(name="Kaputt")
    db_session.add_all([linked_already, broken])
    await db_session.commit()
    fake_db.matches["manufacturer"] = [
        {"id": 1, "label": "Acme Low", "score": 0.7, "type": "manufacturer"},
        {"id": 2, "label": "Acme", "score": 0.8, "type": "manufacturer"},
    ]
    resp = await _bulk(client, csrf, auto_link_exact=False)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    ids = {i["local_id"] for i in body["items"]}
    assert linked_already.id not in ids
    acme = next(i for i in body["items"] if i["local_id"] == entities["mfr"].id)
    assert acme["category"] == "suggested"
    assert [m["id"] for m in acme["matches"]] == [2, 1]
    assert acme["matches"][0]["label"] == "Acme"
    assert body["counts"]["suggested"] == 2

    fake_db.matches["manufacturer"] = []
    body = (await _bulk(client, csrf, auto_link_exact=False)).json()
    assert body["counts"]["none"] == 2


@pytest.mark.asyncio
async def test_bulk_check_auto_link_on_and_off(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    fake_db.matches["manufacturer"] = [
        {"id": 7, "label": "Acme", "score": 1.0, "type": "manufacturer"},
        {"id": 8, "label": "Acme X", "score": 0.7, "type": "manufacturer"},
    ]
    off = (await _bulk(client, csrf, auto_link_exact=False)).json()
    assert off["items"][0]["category"] == "suggested"
    await db_session.refresh(entities["mfr"])
    assert not (entities["mfr"].custom_fields or {}).get("filamentdb_id")

    on = (await _bulk(client, csrf, auto_link_exact=True)).json()
    item = on["items"][0]
    assert item["category"] == "linked" and item["linked_remote_id"] == 7
    await db_session.refresh(entities["mfr"])
    assert entities["mfr"].custom_fields["filamentdb_id"] == 7
    row = (await db_session.scalars(select(FilamentDBContribution))).one()
    assert row.status == "linked"

    # zweiter Lauf: schon verknüpft, wird übersprungen
    again = (await _bulk(client, csrf, auto_link_exact=True)).json()
    assert again["total"] == 0


@pytest.mark.asyncio
async def test_bulk_check_skips_active_submissions_and_marks_blocked(
    auth_client, fake_db, entities, db_session
):
    client, csrf = auth_client
    await _save_token(client, csrf)
    other = Manufacturer(name="Zweiter")
    db_session.add(other)
    await db_session.flush()
    db_session.add(
        FilamentDBContribution(
            entity_type="manufacturer", local_id=other.id, status="pending", created_by=1
        )
    )
    await db_session.commit()
    fake_db.materials = []
    body = (await _bulk(client, csrf, "filament", auto_link_exact=False)).json()
    assert body["counts"]["blocked"] == 0
    item = body["items"][0]
    assert item["category"] != "blocked"

    mfr_body = (await _bulk(client, csrf, auto_link_exact=False)).json()
    assert [i["local_id"] for i in mfr_body["items"]] == [entities["mfr"].id]


@pytest.mark.asyncio
async def test_bulk_check_filament_with_linked_manufacturer(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    entities["mfr"].custom_fields = {"filamentdb_id": 3}
    await db_session.commit()
    fake_db.matches["filament"] = [
        {"id": 11, "label": "Acme PLA Rot", "score": 0.995, "type": "filament"}
    ]
    body = (await _bulk(client, csrf, "filament", auto_link_exact=True)).json()
    assert body["items"][0]["category"] == "linked"
    await db_session.refresh(entities["fil"])
    assert entities["fil"].custom_fields["filamentdb_id"] == 11


@pytest.mark.asyncio
async def test_bulk_check_single_error_does_not_abort(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    db_session.add(Manufacturer(name="Noch einer"))
    await db_session.commit()
    fake_db.fail["POST /contribute/check"] = (500, {"code": "boom", "message": "kaputt"})
    body = (await _bulk(client, csrf, auto_link_exact=False)).json()
    assert body["counts"]["blocked"] == 2
    assert body["items"][0]["blockers"][0]["code"]
    assert "truncated" not in body


@pytest.mark.asyncio
async def test_bulk_candidates_filter_and_total(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    linked = Manufacturer(name="Verknüpft", custom_fields={"filamentdb_id": 4})
    busy = Manufacturer(name="Aktiv")
    db_session.add_all([linked, busy])
    await db_session.flush()
    db_session.add(
        FilamentDBContribution(entity_type="manufacturer", local_id=busy.id, status="pending", created_by=1)
    )
    await db_session.commit()
    before = len(fake_db.requests)
    body = (await _candidates(client, csrf)).json()
    assert body == {"type": "manufacturer", "ids": [entities["mfr"].id], "total": 1}
    assert not any(r[0] == "POST" for r in fake_db.requests[before:])
    fil = (await _candidates(client, csrf, "filament")).json()
    assert fil["ids"] == [entities["fil"].id]


@pytest.mark.asyncio
async def test_bulk_candidates_needs_token_and_permission(
    auth_client, viewer_auth_client, fake_db, entities  # noqa: F811
):
    client, csrf = auth_client
    resp = await _candidates(client, csrf)
    assert resp.status_code >= 400
    viewer, viewer_csrf = viewer_auth_client
    assert (await _candidates(viewer, viewer_csrf)).status_code == 403


@pytest.mark.asyncio
async def test_bulk_check_rejects_too_many_or_empty_ids(auth_client, fake_db, entities):
    client, csrf = auth_client
    await _save_token(client, csrf)
    too_many = await _bulk(client, csrf, ids=list(range(1, 27)))
    assert too_many.status_code == 422
    empty = await _bulk(client, csrf, ids=[])
    assert empty.status_code == 422
    missing = await client.post(
        f"{BASE}/contributions/bulk-check", json={"type": "manufacturer"}, headers=_h(csrf)
    )
    assert missing.status_code == 422


@pytest.mark.asyncio
async def test_bulk_check_skips_ids_no_longer_candidates(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    linked = Manufacturer(name="Inzwischen verknüpft", custom_fields={"filamentdb_id": 4})
    db_session.add(linked)
    await db_session.commit()
    fake_db.matches["manufacturer"] = []
    body = (
        await _bulk(client, csrf, ids=[linked.id, entities["mfr"].id, 987654], auto_link_exact=False)
    ).json()
    assert [i["local_id"] for i in body["items"]] == [entities["mfr"].id]
    assert body["total"] == 1


@pytest.mark.asyncio
async def test_bulk_check_invalid_token_aborts(auth_client, fake_db, entities):
    client, csrf = auth_client
    await _save_token(client, csrf)
    fake_db.fail["POST /contribute/check"] = (
        401,
        {"code": "invalid_token", "message": "no"},
    )
    resp = await _bulk(client, csrf, auto_link_exact=False)
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "filamentdb_token_invalid"


@pytest.mark.asyncio
async def test_bulk_check_needs_contribute_permission(viewer_auth_client, fake_db, entities):  # noqa: F811
    client, csrf = viewer_auth_client
    resp = await _bulk(client, csrf, ids=[1], auto_link_exact=True)
    assert resp.status_code == 403
    assert fake_db.requests == []


@pytest.mark.asyncio
async def test_import_community_profile_with_nested_printer_model(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    entities["printer"].printer_manufacturer = None
    entities["printer"].printer_model = None
    entities["printer"].filamentdb_printer_model_id = None
    await db_session.commit()
    fake_db.profiles[8] = {
        "id": 8,
        "nozzle_temp_c": 210,
        "printer_model": {"id": 3, "manufacturer": "Prusa", "model": "MK4"},
    }
    resp = await client.post(
        f"{BASE}/print-profiles/8/import",
        json={"filament_id": entities["fil"].id, "printer_id": entities["printer"].id},
        headers=_h(csrf),
    )
    assert resp.status_code == 201, resp.text
    created = await db_session.get(FilamentPrinterProfile, resp.json()["id"])
    assert (created.printer_manufacturer, created.printer_model) == ("Prusa", "MK4")
    assert created.filamentdb_printer_model_id == 3


@pytest.mark.asyncio
async def test_print_profile_count_is_cached_and_cleared_on_import(auth_client, fake_db, entities):
    from app.api.v1.filamentdb_contributions import clear_profile_count_cache

    clear_profile_count_cache()
    client, csrf = auth_client
    url = f"{BASE}/print-profiles/count?filament_id=77"
    first = await client.get(url)
    assert first.status_code == 200 and first.json() == {"count": 1}
    params = [r for r in fake_db.requests if r[1] == "/print-profiles"]
    assert len(params) == 1
    assert (await client.get(url)).json() == {"count": 1}
    assert len([r for r in fake_db.requests if r[1] == "/print-profiles"]) == 1

    fake_db.profiles[9] = {"id": 9, "nozzle_temp_c": 210}
    imported = await client.post(
        f"{BASE}/print-profiles/9/import",
        json={"filament_id": entities["fil"].id, "printer_id": entities["printer"].id},
        headers=_h(csrf),
    )
    assert imported.status_code == 201, imported.text
    await client.get(url)
    assert len([r for r in fake_db.requests if r[1] == "/print-profiles"]) == 2


@pytest.mark.asyncio
async def test_print_profile_count_is_null_when_db_fails(auth_client, fake_db):
    from app.api.v1.filamentdb_contributions import clear_profile_count_cache

    clear_profile_count_cache()
    client, _ = auth_client
    fake_db.fail["GET /print-profiles"] = (500, {"code": "boom", "message": "x"})
    resp = await client.get(f"{BASE}/print-profiles/count?filament_id=78")
    assert resp.status_code == 200 and resp.json() == {"count": None}


# ─── Verknüpfung lösen ────────────────────────────────────────────────────


async def _unlink(client, csrf, type_, local_id):
    return await client.post(
        f"{BASE}/contributions/unlink",
        json={"type": type_, "local_id": local_id},
        headers=_h(csrf),
    )


@pytest.mark.asyncio
async def test_unlink_removes_only_filamentdb_id(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    mfr = entities["mfr"]
    mfr.custom_fields = {"other": "keep"}
    await db_session.commit()
    fake_db.matches["manufacturer"] = [{"id": 7, "label": "Acme", "score": 1.0, "type": "manufacturer"}]
    # über Auto-Verknüpfung entsteht die Zeile im Status "linked"
    body = (await _bulk(client, csrf, ids=[mfr.id], auto_link_exact=True)).json()
    assert body["items"][0]["category"] == "linked"
    await db_session.refresh(mfr)
    assert mfr.custom_fields == {"other": "keep", "filamentdb_id": 7}

    resp = await _unlink(client, csrf, "manufacturer", mfr.id)
    assert resp.status_code == 200, resp.text
    await db_session.refresh(mfr)
    assert mfr.custom_fields == {"other": "keep"}
    assert (await db_session.scalars(select(FilamentDBContribution))).first() is None

    # wieder Kandidat, Treffer kommt als Vorschlag
    fake_db.matches["manufacturer"] = [
        {"id": 7, "label": "Acme", "score": 1.0, "type": "manufacturer", "material": "PLA"}
    ]
    again = (await _bulk(client, csrf, ids=[mfr.id], auto_link_exact=False)).json()
    item = again["items"][0]
    assert item["category"] == "suggested"
    assert item["matches"][0]["details"] == {"material": "PLA"}
    assert item["local"]["manufacturer"] == mfr.name


@pytest.mark.asyncio
async def test_unlink_filament_and_missing_object(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    fil = entities["fil"]
    fil.custom_fields = {"filamentdb_id": 3}
    await db_session.commit()
    assert (await _unlink(client, csrf, "filament", fil.id)).status_code == 200
    await db_session.refresh(fil)
    assert "filamentdb_id" not in (fil.custom_fields or {})
    assert (await _unlink(client, csrf, "filament", 999999)).status_code == 404
    assert (await _unlink(client, csrf, "manufacturer", 999999)).status_code == 404


@pytest.mark.asyncio
async def test_unlink_needs_permission(viewer_auth_client, fake_db, entities):  # noqa: F811
    viewer, viewer_csrf = viewer_auth_client
    assert (await _unlink(viewer, viewer_csrf, "manufacturer", entities["mfr"].id)).status_code == 403


# ─── Preise aus der FilaMan-DB ────────────────────────────────────────────

OFFER = {"url": "https://shop.example/pla", "price": 19.9, "currency": "eur"}


@pytest.mark.asyncio
async def test_offers_list_is_public_and_post_uses_token(auth_client, fake_db):
    client, csrf = auth_client
    listed = await client.get(f"{BASE}/filaments/9/offers")
    assert listed.status_code == 200 and listed.json()["offers"][0]["id"] == 7
    await _save_token(client, csrf)
    created = await client.post(f"{BASE}/filaments/9/offers", json=OFFER, headers=_h(csrf))
    assert created.status_code == 201
    assert fake_db.sent("POST", "/filaments/9/offers")[0] == {**OFFER, "currency": "EUR"}


@pytest.mark.asyncio
async def test_offer_report_forwards_reason_and_comment(auth_client, fake_db):
    client, csrf = auth_client
    await _save_token(client, csrf)
    resp = await client.post(
        f"{BASE}/offers/7/report", json={"reason": "wrong_price", "comment": " zu teuer "}, headers=_h(csrf)
    )
    assert resp.status_code == 201 and resp.json() == {"ok": True}
    assert fake_db.sent("POST", "/offers/7/report")[0] == {"reason": "wrong_price", "comment": "zu teuer"}
    bad = await client.post(f"{BASE}/offers/7/report", json={"reason": "other"}, headers=_h(csrf))
    assert bad.status_code == 422


@pytest.mark.asyncio
async def test_offer_invalid_token_and_validation(auth_client, fake_db):
    client, csrf = auth_client
    await _save_token(client, csrf)
    for body in (
        {"price": 1, "currency": "EUR"},
        {**OFFER, "url": "ftp://x.example/a"},
        {**OFFER, "price": 0},
        {**OFFER, "currency": "EU"},
    ):
        resp = await client.post(f"{BASE}/filaments/9/offers", json=body, headers=_h(csrf))
        assert resp.status_code == 422
    assert fake_db.sent("POST", "/filaments/9/offers") == []
    fake_db.fail["POST /filaments/9/offers"] = (401, {"code": "invalid_token", "message": "x"})
    resp = await client.post(f"{BASE}/filaments/9/offers", json=OFFER, headers=_h(csrf))
    assert resp.status_code == 400 and resp.json()["detail"]["code"] == "filamentdb_token_invalid"


@pytest.mark.asyncio
async def test_offer_errors_are_passed_through(auth_client, fake_db):
    client, csrf = auth_client
    await _save_token(client, csrf)
    fake_db.fail["POST /filaments/9/offers"] = (409, {"code": "offer_invalid", "message": "blocked"})
    resp = await client.post(f"{BASE}/filaments/9/offers", json=OFFER, headers=_h(csrf))
    assert resp.status_code == 409 and resp.json()["detail"]["code"] == "offer_invalid"
    fake_db.fail["POST /offers/7/report"] = (409, {"code": "already_reported", "message": "dup"})
    resp = await client.post(f"{BASE}/offers/7/report", json={"reason": "dead_link"}, headers=_h(csrf))
    assert resp.status_code == 409 and resp.json()["detail"]["code"] == "already_reported"


# ─── sendable (Übernahmen aus der DB sind nichts zu Sendendes) ────────────


async def _sendable(client, csrf, type_, local_id):
    resp = await client.post(
        f"{BASE}/contributions/sendable", json={"type": type_, "local_id": local_id}, headers=_h(csrf)
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["sendable"]


async def _linked_filament(db_session, entities, status=None):
    from app.services import filamentdb_contribution_service as svc

    entities["fil"].custom_fields = {"filamentdb_id": 9}
    await db_session.commit()
    if status:
        db_session.add(
            FilamentDBContribution(
                entity_type="filament", local_id=entities["fil"].id, status=status, payload_hash="old"
            )
        )
        await db_session.commit()
    return (await svc.build(db_session, "filament", entities["fil"].id)).payload


async def _row_hash(db_session, local_id):
    db_session.expire_all()
    row = await db_session.scalar(
        select(FilamentDBContribution).where(FilamentDBContribution.local_id == local_id)
    )
    return row.payload_hash


@pytest.mark.asyncio
async def test_sendable_linked_manufacturer_is_false_without_network(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    entities["mfr"].custom_fields = {"filamentdb_id": 3}
    await db_session.commit()
    assert await _sendable(client, csrf, "manufacturer", entities["mfr"].id) is False
    assert fake_db.requests == []
    assert await _sendable(client, csrf, "manufacturer", 99999) is True


@pytest.mark.asyncio
async def test_sendable_equal_filament_is_false_and_stamps_row(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    payload = await _linked_filament(db_session, entities, status="linked")
    assert payload
    # numerisch gleich, aber als Text "1.250"-Stil
    fake_db.filaments[9] = {k: (f"{v:.3f}" if isinstance(v, float) else v) for k, v in payload.items()}
    assert await _sendable(client, csrf, "filament", entities["fil"].id) is False
    assert await _row_hash(db_session, entities["fil"].id) != "old"


@pytest.mark.asyncio
async def test_sendable_differing_filament_is_true_and_not_stamped(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    fil_id = entities["fil"].id
    payload = await _linked_filament(db_session, entities, status="linked")
    remote = dict(payload)
    remote[next(iter(remote))] = 123456
    fake_db.filaments[9] = remote
    assert await _sendable(client, csrf, "filament", fil_id) is True
    assert await _row_hash(db_session, fil_id) == "old"
    fake_db.filaments[9] = {}  # Key fehlt in der DB
    assert await _sendable(client, csrf, "filament", fil_id) is True


@pytest.mark.asyncio
async def test_sendable_404_is_false_and_other_error_is_true(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _linked_filament(db_session, entities, status="linked")
    fake_db.dead_filaments.add(9)
    assert await _sendable(client, csrf, "filament", entities["fil"].id) is False  # tote ID
    fake_db.dead_filaments.discard(9)
    fake_db.fail["GET /filaments/9"] = (500, {"code": "boom", "message": "x"})
    assert await _sendable(client, csrf, "filament", entities["fil"].id) is True


@pytest.mark.asyncio
async def test_sendable_pending_filament_stays_true_unstamped(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    payload = await _linked_filament(db_session, entities, status="pending")
    fake_db.filaments[9] = dict(payload)
    assert await _sendable(client, csrf, "filament", entities["fil"].id) is True
    assert await _row_hash(db_session, entities["fil"].id) == "old"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending", "waiting"])
async def test_sendable_pending_or_waiting_linked_protected_is_false(
    auth_client, fake_db, entities, db_session, status
):
    client, csrf = auth_client
    payload = await _linked_filament(db_session, entities, status=status)
    fake_db.filaments[9] = {**payload, "designation": "Anders"}
    assert await _sendable(client, csrf, "filament", entities["fil"].id) is True
    entities["fil"].fdb_protected = True
    await db_session.commit()
    assert await _sendable(client, csrf, "filament", entities["fil"].id) is False


@pytest.mark.asyncio
async def test_sendable_needs_contribute_permission(viewer_auth_client, fake_db, entities):  # noqa: F811
    client, csrf = viewer_auth_client
    resp = await client.post(
        f"{BASE}/contributions/sendable", json={"type": "filament", "local_id": entities["fil"].id}, headers=_h(csrf)
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_changed_false_for_linked_printer_model_true_for_pending_manufacturer(
    auth_client, fake_db, entities, db_session
):
    client, csrf = auth_client
    await _save_token(client, csrf)
    resp = await _submit(client, csrf, "printer_model", entities["printer"].id)
    assert resp.status_code == 200, resp.text
    entities["printer"].printer_model = "X1C Changed"
    await db_session.commit()
    assert (await _listed(client, "printer_model", entities["printer"].id))["changed"] is True
    entities["printer"].filamentdb_printer_model_id = 77
    await db_session.commit()
    assert (await _listed(client, "printer_model", entities["printer"].id))["changed"] is False


# ─── Edit-Payload wird auf echte Unterschiede gekuerzt (Name, SKU, Farben) ───


async def _narrowed(db_session, fil_id, remote):
    from app.services import filamentdb_contribution_service as svc

    b = await svc.build(db_session, "filament", fil_id)
    return svc._narrow_filament_edit(b, remote), b


def _same_remote(payload):
    """FDB-Eintrag mit exakt den lokalen Werten (Zahlen als Text, Hex gross)."""
    remote = {k: (f"{v:.3f}" if isinstance(v, float) else v) for k, v in payload.items()}
    remote["colors"] = [
        {**c, "hex_code": c["hex_code"].upper(), "color_name": "Anderer Name"} for c in payload["colors"]
    ]
    remote["color_mode"] = "single"
    return remote


@pytest.mark.asyncio
async def test_equal_values_narrow_to_nothing_even_with_hex_case_and_color_names(entities, db_session):
    fil_id = entities["fil"].id
    entities["fil"].custom_fields = {"filamentdb_id": 9}
    await db_session.commit()
    from app.services import filamentdb_contribution_service as svc

    payload = (await svc.build(db_session, "filament", fil_id)).payload
    narrowed, _ = await _narrowed(db_session, fil_id, _same_remote(payload))
    assert narrowed == {}


@pytest.mark.asyncio
async def test_changed_name_sku_and_color_are_sent_alone(entities, db_session):
    fil_id = entities["fil"].id
    entities["fil"].custom_fields = {"filamentdb_id": 9}
    await db_session.commit()
    from app.services import filamentdb_contribution_service as svc

    payload = (await svc.build(db_session, "filament", fil_id)).payload
    remote = _same_remote(payload)
    remote["designation"] = "Old name"
    remote["sku"] = "OLD"
    narrowed, _ = await _narrowed(db_session, fil_id, remote)
    assert narrowed == {"designation": "Acme PLA Rot", "sku": "SKU1"}

    remote = _same_remote(payload)
    remote["colors"] = [{"hex_code": "#00ff00", "color_name": "Gruen", "position": 1}]
    narrowed, _ = await _narrowed(db_session, fil_id, remote)
    assert narrowed["hex_color"] == "#ff0000" and narrowed["colors"][0]["hex_code"] == "#ff0000"
    assert set(narrowed) == {"colors", "hex_color"}

    remote = _same_remote(payload)
    remote["colors"] = [{"hex_code": "#ff0000", "color_name": "x", "position": 1}]
    remote["color_mode"] = "multi"
    narrowed, _ = await _narrowed(db_session, fil_id, remote)
    assert narrowed == {"color_mode": "single"} or "color_mode" in narrowed


@pytest.mark.asyncio
async def test_incomplete_local_colors_are_never_sent(entities, db_session):
    fil_id = entities["fil"].id
    entities["fil"].custom_fields = {"filamentdb_id": 9}
    entities["mfr"]  # noqa: B018
    db_session.add(Color(name="Ohne Hex", hex_code="#12"))
    await db_session.flush()
    extra = await db_session.scalar(select(Color).where(Color.name == "Ohne Hex"))
    db_session.add(FilamentColor(filament_id=fil_id, color_id=extra.id, position=2))
    await db_session.commit()
    from app.services import filamentdb_contribution_service as svc

    b = await svc.build(db_session, "filament", fil_id)
    assert b.colors_complete is False
    narrowed = svc._narrow_filament_edit(b, {"colors": [{"hex_code": "#00ff00", "position": 1}]})
    assert "colors" not in narrowed and "hex_color" not in narrowed


@pytest.mark.asyncio
async def test_get_failure_drops_color_fields_but_keeps_rest(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    entities["fil"].custom_fields = {"filamentdb_id": 9}
    await db_session.commit()
    fake_db.fail["GET /filaments/9"] = (500, {"code": "boom", "message": "x"})
    resp = await _submit(client, csrf, "filament", entities["fil"].id)
    assert resp.status_code == 200, resp.text
    data = fake_db.sent("POST", "/contribute")[0]["data"]
    assert "colors" not in data and "hex_color" not in data and data["designation"] == "Acme PLA Rot"


@pytest.mark.asyncio
async def test_preview_blocks_when_nothing_differs(auth_client, fake_db, entities, db_session):
    from app.services import filamentdb_contribution_service as svc

    client, csrf = auth_client
    entities["fil"].custom_fields = {"filamentdb_id": 9}
    await db_session.commit()
    fil_id = entities["fil"].id
    payload = (await svc.build(db_session, "filament", fil_id)).payload
    fake_db.filaments[9] = _same_remote(payload)
    await _save_token(client, csrf)
    resp = await client.post(
        f"{BASE}/contributions/preview", json={"type": "filament", "local_id": fil_id}, headers=_h(csrf)
    )
    assert resp.status_code == 200, resp.text
    assert [b["code"] for b in resp.json()["blockers"]] == ["no_changes"]


# ─── Hersteller-Updates: Kuerzen, Baseline, Freigabe, Trennen ────────────


async def _linked_mfr(db_session, entities, status=None, name_hash=None):
    from app.services import filamentdb_contribution_service as svc

    mfr = entities["mfr"]
    mfr.custom_fields = {"filamentdb_id": 3}
    mfr.url = "https://acme.example"
    await db_session.commit()
    if status:
        db_session.add(
            FilamentDBContribution(
                entity_type="manufacturer",
                local_id=mfr.id,
                status=status,
                remote_entity_id=3,
                payload_hash=name_hash or svc.manufacturer_fingerprint(mfr.name, mfr.url),
            )
        )
        await db_session.commit()
    return mfr


@pytest.mark.asyncio
async def test_link_issues_requires_authentication(client):
    resp = await client.get(f"{BASE}/link-issues")
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_manufacturer_narrow_edit_equal_dead_and_name_always(entities, db_session, fake_db):
    from app.services import filamentdb_contribution_service as svc

    mfr = await _linked_mfr(db_session, entities)
    fake_db.manufacturers[3] = {"name": "Acme", "website": "https://acme.example "}
    b = await svc.build(db_session, "manufacturer", mfr.id)
    assert b.mode == "edit" and b.entity_id == 3
    assert await svc.narrow_edit(b) == "ok" and b.payload == {}

    fake_db.manufacturers[3] = {"name": "Acme", "website": None}  # nur Website weicht ab
    b = await svc.build(db_session, "manufacturer", mfr.id)
    assert await svc.narrow_edit(b) == "ok"
    assert b.payload == {"name": "Acme", "website": "https://acme.example"}

    fake_db.manufacturers[3] = {"name": "Old Acme", "website": "https://acme.example"}  # nur Name
    b = await svc.build(db_session, "manufacturer", mfr.id)
    assert await svc.narrow_edit(b) == "ok" and b.payload == {"name": "Acme"}

    fake_db.fail["GET /manufacturers/3"] = (500, {"code": "boom", "message": "x"})  # Netzwerkfehler: ungekuerzt
    b = await svc.build(db_session, "manufacturer", mfr.id)
    assert await svc.narrow_edit(b) == "unknown"
    assert b.payload == {"name": "Acme", "website": "https://acme.example"}
    fake_db.fail.clear()

    fake_db.dead_manufacturers.add(3)
    b = await svc.build(db_session, "manufacturer", mfr.id)
    assert await svc.narrow_edit(b) == "dead" and b.payload == {}


@pytest.mark.asyncio
async def test_manufacturer_preview_and_submit_use_narrowing(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    mfr = await _linked_mfr(db_session, entities)
    ref = {"type": "manufacturer", "local_id": mfr.id}

    fake_db.manufacturers[3] = {"name": "Acme", "website": "https://acme.example"}
    resp = await client.post(f"{BASE}/contributions/preview", json=ref, headers=_h(csrf))
    assert [b["code"] for b in resp.json()["blockers"]] == ["no_changes"]

    fake_db.dead_manufacturers.add(3)
    resp = await client.post(f"{BASE}/contributions/preview", json=ref, headers=_h(csrf))
    assert [b["code"] for b in resp.json()["blockers"]] == ["link_dead"]
    resp = await _submit(client, csrf, "manufacturer", mfr.id)
    assert resp.status_code == 409 and resp.json()["detail"]["code"] == "link_dead"
    assert fake_db.sent("POST", "/contribute") == []
    fake_db.dead_manufacturers.clear()

    fake_db.manufacturers[3] = {"name": "Acme", "website": None}
    resp = await _submit(client, csrf, "manufacturer", mfr.id)  # verknuepft, keine Zeile: sendet entity_id
    assert resp.status_code == 200 and resp.json()["status"] == "pending"
    sent = fake_db.sent("POST", "/contribute")[0]
    assert sent["entity_id"] == 3 and sent["data"] == {"name": "Acme", "website": "https://acme.example"}


@pytest.mark.asyncio
async def test_manufacturer_submit_equal_values_marks_no_changes(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    mfr = await _linked_mfr(db_session, entities)
    fake_db.manufacturers[3] = {"name": "Acme", "website": "https://acme.example"}
    resp = await _submit(client, csrf, "manufacturer", mfr.id)
    assert resp.status_code == 200 and resp.json()["status"] == "linked"
    assert fake_db.sent("POST", "/contribute") == []


@pytest.mark.asyncio
async def test_sendable_manufacturer_with_row_equal_stamps_and_differing_is_true(
    auth_client, fake_db, entities, db_session
):
    client, csrf = auth_client
    mfr_id = (await _linked_mfr(db_session, entities, status="linked", name_hash="old")).id
    fake_db.manufacturers[3] = {"name": "Acme", "website": "https://acme.example"}
    assert await _sendable(client, csrf, "manufacturer", mfr_id) is False
    assert await _row_hash(db_session, mfr_id) != "old"  # als synchron gestempelt

    row = await db_session.scalar(
        select(FilamentDBContribution).where(FilamentDBContribution.local_id == mfr_id)
    )
    row.payload_hash = "old"
    await db_session.commit()
    fake_db.manufacturers[3] = {"name": "Acme", "website": "https://other.example"}
    assert await _sendable(client, csrf, "manufacturer", mfr_id) is True
    assert await _row_hash(db_session, mfr_id) == "old"

    fake_db.dead_manufacturers.add(3)  # tote ID: nicht sendbar
    assert await _sendable(client, csrf, "manufacturer", mfr_id) is False


@pytest.mark.asyncio
async def test_patch_creates_baseline_only_for_linked_name_or_url_change(auth_client, entities, db_session):
    client, csrf = auth_client
    mfr = entities["mfr"]
    mfr_id = mfr.id

    async def rows():
        db_session.expire_all()
        return (
            await db_session.scalars(
                select(FilamentDBContribution).where(FilamentDBContribution.local_id == mfr_id)
            )
        ).all()

    # unverknuepft: keine Zeile
    resp = await client.patch(f"/api/v1/manufacturers/{mfr_id}", json={"url": "https://a.example"}, headers=_h(csrf))
    assert resp.status_code == 200
    assert await rows() == []

    mfr = await db_session.get(Manufacturer, mfr_id)
    mfr.custom_fields = {"filamentdb_id": 3}
    await db_session.commit()
    # verknuepft, aber ohne name/url-Aenderung: keine Zeile
    resp = await client.patch(f"/api/v1/manufacturers/{mfr_id}", json={"spool_material": "PLA"}, headers=_h(csrf))
    assert resp.status_code == 200 and await rows() == []

    # Relink (andere ID) mit Namensaenderung: keine Zeile
    resp = await client.patch(
        f"/api/v1/manufacturers/{mfr_id}",
        json={"name": "Acme 2", "custom_fields": {"filamentdb_id": 4}},
        headers=_h(csrf),
    )
    assert resp.status_code == 200 and await rows() == []

    # verknuepft + Namensaenderung: Baseline mit dem ALTEN Stand, changed True
    from app.services import filamentdb_contribution_service as svc

    resp = await client.patch(f"/api/v1/manufacturers/{mfr_id}", json={"name": "Acme 3"}, headers=_h(csrf))
    assert resp.status_code == 200
    [row] = await rows()
    assert row.status == "linked" and row.remote_entity_id == 4
    assert row.payload_hash == svc.manufacturer_fingerprint("Acme 2", "https://a.example")
    serialized = await svc.serialize(db_session, row)
    assert serialized["changed"] is True

    # zweite Aenderung ueberschreibt die Baseline nicht
    resp = await client.patch(f"/api/v1/manufacturers/{mfr_id}", json={"name": "Acme 4"}, headers=_h(csrf))
    assert resp.status_code == 200
    [row] = await rows()
    assert row.payload_hash == svc.manufacturer_fingerprint("Acme 2", "https://a.example")


@pytest.mark.asyncio
async def test_baseline_flushes_mfr_change_outside_savepoint(db_session, entities):
    """Ein echter Fehler beim Flush der Herstelleraenderung wird nicht verschluckt."""
    from sqlalchemy.exc import IntegrityError

    from app.services import filamentdb_contribution_service as svc

    other = Manufacturer(name="Other")
    db_session.add(other)
    await db_session.flush()
    mfr = entities["mfr"]
    mfr.custom_fields = {"filamentdb_id": 3}
    mfr.name = "Other"  # Namenskollision (unique)
    with pytest.raises(IntegrityError):
        await svc.record_manufacturer_baseline(db_session, mfr, "Acme", None, None)
    await db_session.rollback()


@pytest.mark.asyncio
async def test_approval_and_rejection_of_manufacturer_edit_keep_link(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    mfr = await _linked_mfr(db_session, entities)
    fake_db.manufacturers[3] = {"name": "Old", "website": "https://acme.example"}
    resp = await _submit(client, csrf, "manufacturer", mfr.id)
    sub_id = resp.json()["remote_submission_id"]
    assert resp.json()["remote_entity_id"] == 3

    fake_db.approve(sub_id, 3)
    listed = (await client.post(f"{BASE}/contributions/refresh", headers=_h(csrf))).json()["items"]
    assert listed[0]["status"] == "approved" and listed[0]["remote_entity_id"] == 3
    await db_session.refresh(mfr)
    assert mfr.custom_fields["filamentdb_id"] == 3

    fake_db.manufacturers[3] = {"name": "Older", "website": "https://acme.example"}
    resp = await _submit(client, csrf, "manufacturer", mfr.id)
    sub_id = resp.json()["remote_submission_id"]
    fake_db.submissions[sub_id]["status"] = "rejected"
    listed = (await client.post(f"{BASE}/contributions/refresh", headers=_h(csrf))).json()["items"]
    assert listed[0]["status"] == "rejected"
    await db_session.refresh(mfr)
    assert mfr.custom_fields["filamentdb_id"] == 3


@pytest.mark.asyncio
async def test_unlink_clears_link_issues_and_allows_create_again(auth_client, fake_db, entities, db_session):
    from types import SimpleNamespace

    from app.core.cache import response_cache
    from app.services import filamentdb_import_service as imp
    from app.services import filamentdb_contribution_service as svc
    from app.services.filamentdb_import_service import FilamentDBImportService

    client, csrf = auth_client
    await _save_token(client, csrf)
    mfr = await _linked_mfr(db_session, entities, status="approved")
    mfr_id = mfr.id

    async def fake_fetch(self, *a, **k):
        return SimpleNamespace(
            snapshot_id="s", synced_at=None, data={"manufacturers": [{"id": 9, "name": "Else"}], "filaments": [{"id": 1}]}
        )

    mp = pytest.MonkeyPatch()
    try:
        mp.setattr(FilamentDBImportService, "_fetch_sync_data", fake_fetch)
        imp.reset_link_check_cache()
        out = await imp.link_issues_overview(db_session)
        assert [m["local_id"] for m in out["manufacturers"]] == [mfr_id]  # ID 3 existiert in der DB nicht

        resp = await client.delete(f"/api/v1/manufacturers/{mfr_id}/filamentdb-link", headers=_h(csrf))
        assert resp.status_code == 204
        imp.reset_link_check_cache()
        out = await imp.link_issues_overview(db_session)
        assert out["manufacturers"] == []
    finally:
        mp.undo()
        imp.reset_link_check_cache()
        response_cache.clear()

    rows = (
        await db_session.scalars(select(FilamentDBContribution).where(FilamentDBContribution.local_id == mfr_id))
    ).all()
    assert rows == []  # alte Freigabezeile entfernt
    b = await svc.build(db_session, "manufacturer", mfr_id)
    assert b.mode == "create" and b.entity_id is None
    assert await svc.is_sendable(db_session, "manufacturer", mfr_id) is True


# ─── Schutz vor dem Abgleich ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_protected_linked_entries_are_never_sendable_or_changed(auth_client, fake_db, entities, db_session):
    from app.services import filamentdb_contribution_service as svc

    client, csrf = auth_client
    payload = await _linked_filament(db_session, entities, status="linked")
    fil_id = entities["fil"].id
    fake_db.filaments[9] = {**payload, "designation": "Anders"}  # weicht ab
    assert await _sendable(client, csrf, "filament", fil_id) is True
    entities["fil"].fdb_protected = True
    await db_session.commit()
    assert await _sendable(client, csrf, "filament", fil_id) is False
    row = await svc.get_row(db_session, "filament", fil_id)
    assert (await svc.serialize(db_session, row))["changed"] is False

    # Hersteller: nur das eigene Flag zaehlt; ohne Vererbung bleibt das Filament sendbar
    entities["fil"].fdb_protected = False
    mfr = await _linked_mfr(db_session, entities, status="linked", name_hash="old")
    fake_db.manufacturers[3] = {"name": "Acme", "website": None}
    assert await _sendable(client, csrf, "manufacturer", mfr.id) is True
    mfr.fdb_protected = True
    await db_session.commit()
    assert await _sendable(client, csrf, "manufacturer", mfr.id) is False
    mrow = await svc.get_row(db_session, "manufacturer", mfr.id)
    assert (await svc.serialize(db_session, mrow))["changed"] is False
    assert await _sendable(client, csrf, "filament", fil_id) is True  # keine Vererbung
    mfr.fdb_protect_filaments = True
    await db_session.commit()
    assert await _sendable(client, csrf, "filament", fil_id) is False  # Vererbung an
    # explizites Einreichen bleibt moeglich
    await _save_token(client, csrf)
    resp = await _submit(client, csrf, "filament", fil_id)
    assert resp.status_code == 200 and resp.json()["status"] == "pending"


@pytest.mark.asyncio
async def test_bulk_omits_protected_entries(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    entities["mfr"].fdb_protected = True
    await db_session.commit()
    fake_db.matches["manufacturer"] = [{"id": 7, "label": "Acme", "score": 1.0, "type": "manufacturer"}]
    # nicht als Kandidat angeboten
    assert (await _candidates(client, csrf, "manufacturer")).json()["ids"] == []
    # ein direkt angefragter geschuetzter Eintrag wird still uebersprungen und nie verknuepft
    body = (await _bulk(client, csrf, ids=[entities["mfr"].id], auto_link_exact=True)).json()
    assert body["items"] == [] and body["total"] == 0
    await db_session.refresh(entities["mfr"])
    assert not (entities["mfr"].custom_fields or {}).get("filamentdb_id")


@pytest.mark.asyncio
async def test_bulk_candidates_omit_filaments_protected_via_manufacturer(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    fil_id = entities["fil"].id
    assert fil_id in (await _candidates(client, csrf, "filament")).json()["ids"]
    entities["mfr"].fdb_protected = True
    entities["mfr"].fdb_protect_filaments = True
    await db_session.commit()
    assert fil_id not in (await _candidates(client, csrf, "filament")).json()["ids"]


@pytest.mark.asyncio
@pytest.mark.parametrize("protected", [False, True])
async def test_dependency_manufacturer_auto_link_also_when_protected(
    auth_client, fake_db, entities, db_session, protected
):
    client, csrf = auth_client
    await _save_token(client, csrf)
    entities["mfr"].fdb_protected = protected
    await db_session.commit()
    fake_db.matches["manufacturer"] = [{"id": 7, "label": "Acme", "score": 1.0, "type": "manufacturer"}]
    await _submit(client, csrf, "filament", entities["fil"].id)
    await db_session.refresh(entities["mfr"])
    # Auch ein geschuetzter Hersteller wird verknuepft (sonst doppelte Einreichung); Felder bleiben unberuehrt.
    assert (entities["mfr"].custom_fields or {}).get("filamentdb_id")
    assert entities["mfr"].fdb_protected is protected
    assert entities["mfr"].name == "Acme"


# ─── Felder beim Verknüpfen übernehmen (adopt_fields) ─────────────────────

ADOPT_REMOTE = {
    "material": {"id": 5, "name": "PETG"},
    "designation": "Acme PETG Blau",
    "color_name": "Blau",
    "diameter_mm": 2.85,
    "density_g_cm3": 1.27,
    "nominal_weight_g": 750,
    "temp_nozzle_min": 220,
    "temp_nozzle_max": 250,
    "temp_bed": 80,
    "color_mode": "multi",
}


async def _adopt_link(client, csrf, fake_db, fil_id, fields, remote=None, **extra):
    # Filamente lassen sich erst prüfen, wenn der Hersteller verknüpft ist.
    fake_db.matches = {"manufacturer": [{"id": 11, "score": 0.8}], "filament": [{"id": 12, "score": 0.8}]}
    mfr_id = (await client.get(f"/api/v1/filaments/{fil_id}")).json()["manufacturer_id"]
    mfr_link = await _submit(client, csrf, "manufacturer", mfr_id, action="link", match_id=11)
    assert mfr_link.status_code in (200, 400, 403), mfr_link.text
    fake_db.filaments[12] = remote if remote is not None else ADOPT_REMOTE
    if fields is not None:
        extra["adopt_fields"] = fields
    return await _submit(client, csrf, "filament", fil_id, action="link", match_id=12, **extra)


@pytest.mark.asyncio
async def test_link_adopts_only_selected_fields(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    fil = entities["fil"]
    resp = await _adopt_link(client, csrf, fake_db, fil.id, ["designation", "temp_bed", "temp_nozzle_max"])
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "linked"
    assert fake_db.sent("POST", "/contribute") == []
    await db_session.refresh(fil)
    assert fil.designation == "Acme PETG Blau"
    assert fil.bed_temp_range_c == {"min": 80, "max": 80}
    assert fil.extruder_temp_range_c == {"min": 190, "max": 250}  # nur Maximum, Minimum bleibt
    assert fil.custom_fields["filamentdb_id"] == 12
    # alles andere unverändert
    assert fil.material_type == "PLA"
    assert fil.diameter_mm == 1.75
    assert fil.density_g_cm3 is None
    assert fil.raw_material_weight_g is None
    assert fil.manufacturer_color_name is None
    assert fil.color_mode == "single"


@pytest.mark.asyncio
async def test_link_adopts_all_allowed_fields(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    fil = entities["fil"]
    resp = await _adopt_link(client, csrf, fake_db, fil.id, list(ADOPT_REMOTE))
    assert resp.status_code == 200, resp.text
    await db_session.refresh(fil)
    assert (fil.material_type, fil.designation, fil.manufacturer_color_name) == ("PETG", "Acme PETG Blau", "Blau")
    assert (fil.diameter_mm, fil.density_g_cm3, fil.raw_material_weight_g) == (2.85, 1.27, 750)
    assert fil.extruder_temp_range_c == {"min": 220, "max": 250}
    assert fil.bed_temp_range_c == {"min": 80, "max": 80}
    assert fil.color_mode == "multi"


@pytest.mark.asyncio
async def test_link_adopt_takes_values_from_server_not_client(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    fil = entities["fil"]
    resp = await _adopt_link(
        client, csrf, fake_db, fil.id, ["designation"], values={"designation": "vom Client"}
    )
    assert resp.status_code == 200, resp.text
    await db_session.refresh(fil)
    assert fil.designation == "Acme PETG Blau"


@pytest.mark.asyncio
async def test_link_adopt_marks_filament_in_sync(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    fil = entities["fil"]
    resp = await _adopt_link(client, csrf, fake_db, fil.id, ["designation"])
    assert resp.status_code == 200, resp.text
    from app.services import filamentdb_contribution_service as svc

    row = await svc.get_row(db_session, "filament", fil.id)
    await db_session.refresh(row)
    assert row.payload_hash == await svc.local_fingerprint(db_session, "filament", fil.id)


@pytest.mark.asyncio
async def test_link_adopt_unknown_field_is_422(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    fil = entities["fil"]
    resp = await _adopt_link(client, csrf, fake_db, fil.id, ["designation", "price"])
    assert resp.status_code == 422
    resp = await _adopt_link(client, csrf, fake_db, fil.id, ["custom_fields"])
    assert resp.status_code == 422
    await db_session.refresh(fil)
    assert fil.designation == "Acme PLA Rot"
    assert "filamentdb_id" not in (fil.custom_fields or {})


@pytest.mark.asyncio
async def test_adopt_fields_only_allowed_for_linking_filaments(auth_client, fake_db, entities):
    client, csrf = auth_client
    await _save_token(client, csrf)
    fake_db.matches = {"filament": [{"id": 12, "score": 0.8}], "manufacturer": [{"id": 11, "score": 0.8}]}
    sub = await _submit(client, csrf, "filament", entities["fil"].id, action="submit", adopt_fields=["designation"])
    assert sub.status_code == 422
    mfr = await _submit(
        client, csrf, "manufacturer", entities["mfr"].id, action="link", match_id=11, adopt_fields=["designation"]
    )
    assert mfr.status_code == 422
    assert fake_db.sent("POST", "/contribute") == []


@pytest.mark.asyncio
async def test_link_adopt_protected_filament_is_409_and_unchanged(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    fil = entities["fil"]
    fil.fdb_protected = True
    await db_session.commit()
    resp = await _adopt_link(client, csrf, fake_db, fil.id, ["designation"])
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "filament_protected"
    await db_session.refresh(fil)
    assert fil.designation == "Acme PLA Rot"
    assert "filamentdb_id" not in (fil.custom_fields or {})


@pytest.mark.asyncio
async def test_link_adopt_needs_update_permission(normal_user, client, fake_db, entities, db_session):
    cl, csrf = await _create_session(client, db_session, normal_user.id)
    await cl.put(f"{BASE}/token", json={"token": TOKEN}, headers=_h(csrf))
    fil = entities["fil"]
    resp = await _adopt_link(cl, csrf, fake_db, fil.id, ["designation"])
    assert resp.status_code == 403
    await db_session.refresh(fil)
    assert fil.designation == "Acme PLA Rot"


@pytest.mark.asyncio
async def test_link_adopt_material_change_clears_bambu_idx(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    fil = entities["fil"]
    db_session.add_all(
        [
            FilamentPrinterParam(
                filament_id=fil.id, printer_id=entities["printer"].id, param_key="bambu_idx", param_value="GFA00"
            ),
            FilamentPrinterParam(
                filament_id=fil.id, printer_id=entities["printer"].id, param_key="bambu_slicer_setting_id", param_value="keep"
            ),
        ]
    )
    await db_session.commit()

    async def keys():
        rows = await db_session.scalars(
            select(FilamentPrinterParam.param_key).where(FilamentPrinterParam.filament_id == fil.id)
        )
        return sorted(rows.all())

    # gleiches Material (nur andere Schreibweise): bambu_idx bleibt
    same = await _adopt_link(client, csrf, fake_db, fil.id, ["material"], remote={"material": {"name": "pla"}})
    assert same.status_code == 200, same.text
    assert await keys() == ["bambu_idx", "bambu_slicer_setting_id"]

    await db_session.refresh(fil)
    fil.custom_fields = None
    await db_session.commit()
    resp = await _adopt_link(client, csrf, fake_db, fil.id, ["material"], remote={"material": {"name": "PETG"}})
    assert resp.status_code == 200, resp.text
    await db_session.refresh(fil)
    assert fil.material_type == "PETG"
    assert await keys() == ["bambu_slicer_setting_id"]


@pytest.mark.asyncio
async def test_link_without_adopt_fields_behaves_as_before(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    fil = entities["fil"]
    for fields in (None, []):
        fil.custom_fields = None
        await db_session.commit()
        resp = await _adopt_link(client, csrf, fake_db, fil.id, fields)
        assert resp.status_code == 200, resp.text
        assert not [r for r in fake_db.requests if r[1] == "/filaments/12"]  # nichts vom Server geholt
    await db_session.refresh(fil)
    assert fil.designation == "Acme PLA Rot" and fil.material_type == "PLA"
    assert fil.custom_fields["filamentdb_id"] == 12


@pytest.mark.asyncio
async def test_link_adopt_invalid_temperature_range_is_422(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    fil = entities["fil"]
    resp = await _adopt_link(client, csrf, fake_db, fil.id, ["temp_nozzle_max"], remote={"temp_nozzle_max": 150})
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "adopt_value_invalid"
    await db_session.refresh(fil)
    assert fil.extruder_temp_range_c == {"min": 190, "max": 230}


# ─── Alpha (#rrggbbaa) ────────────────────────────────────────────────────


async def _set_colors(db_session, entities, *hexes):
    """Farben des Test-Filaments auf die Hexwerte setzen (Position 1..n)."""
    fil = entities["fil"]
    fil.custom_fields = {"filamentdb_id": 9}
    links = (
        await db_session.scalars(select(FilamentColor).where(FilamentColor.filament_id == fil.id))
    ).all()
    for link in links:
        await db_session.delete(link)
    await db_session.flush()
    for position, hex_code in enumerate(hexes, start=1):
        color = Color(name=f"Farbe {position}", hex_code=hex_code)
        db_session.add(color)
        await db_session.flush()
        db_session.add(FilamentColor(filament_id=fil.id, color_id=color.id, position=position))
    await db_session.commit()
    return fil.id


def _fdb_entry(payload, *colors):
    """FDB-Eintrag mit den lokalen Stammwerten und den Farben (hex, name)."""
    return {
        **payload,
        "color_mode": "single",
        "colors": [
            {"hex_code": h, "color_name": n, "position": i} for i, (h, n) in enumerate(colors, start=1)
        ],
    }


@pytest.mark.asyncio
async def test_payload_sends_alpha_and_drops_opaque_ff(entities, db_session):
    from app.services import filamentdb_contribution_service as svc

    fil_id = await _set_colors(db_session, entities, "#FF000080", "#00FF00FF", "#0000FF")
    payload = (await svc.build(db_session, "filament", fil_id)).payload
    assert [c["hex_code"] for c in payload["colors"]] == ["#ff000080", "#00ff00", "#0000ff"]
    assert payload["hex_color"] == "#ff000080"


@pytest.mark.asyncio
async def test_fingerprint_changes_only_for_real_alpha(entities, db_session):
    from app.services import filamentdb_contribution_service as svc

    fil_id = await _set_colors(db_session, entities, "#FF0000")
    color = await db_session.scalar(select(Color).where(Color.name == "Farbe 1"))
    opaque = await svc.local_fingerprint(db_session, "filament", fil_id)
    color.hex_code = "#FF0000FF"
    await db_session.commit()
    assert await svc.local_fingerprint(db_session, "filament", fil_id) == opaque
    color.hex_code = "#FF000080"
    await db_session.commit()
    assert await svc.local_fingerprint(db_session, "filament", fil_id) != opaque


@pytest.mark.asyncio
async def test_local_alpha_against_opaque_or_other_alpha_is_a_change_with_fdb_name(entities, db_session):
    from app.services import filamentdb_contribution_service as svc

    fil_id = await _set_colors(db_session, entities, "#FF000080")
    payload = (await svc.build(db_session, "filament", fil_id)).payload
    for remote_hex in ("#FF0000", "#FF000040"):
        narrowed, _ = await _narrowed(db_session, fil_id, _fdb_entry(payload, (remote_hex, "Klarrot")))
        assert set(narrowed) == {"colors", "hex_color"}
        assert narrowed["hex_color"] == narrowed["colors"][0]["hex_code"] == "#ff000080"
        assert narrowed["colors"][0]["color_name"] == "Klarrot"


@pytest.mark.asyncio
async def test_local_opaque_against_fdb_alpha_is_no_change(entities, db_session):
    from app.services import filamentdb_contribution_service as svc

    fil_id = await _set_colors(db_session, entities, "#FF0000", "#00FF00")
    payload = (await svc.build(db_session, "filament", fil_id)).payload
    remote = _fdb_entry(payload, ("#FF000080", "A"), ("#00FF00", "B"))
    remote["hex_color"] = "#FF000080"
    narrowed, _ = await _narrowed(db_session, fil_id, remote)
    assert narrowed == {}


@pytest.mark.asyncio
async def test_name_only_change_keeps_fdb_alpha(entities, db_session):
    from app.services import filamentdb_contribution_service as svc

    fil_id = await _set_colors(db_session, entities, "#FF0000")
    entities["fil"].manufacturer_color_name = "Signalrot"
    await db_session.commit()
    payload = (await svc.build(db_session, "filament", fil_id)).payload
    remote = _fdb_entry(payload, ("#FF000080", "Alt"))
    remote["color_name"] = "Alt"
    narrowed, _ = await _narrowed(db_session, fil_id, remote)
    assert narrowed["hex_color"] == narrowed["colors"][0]["hex_code"] == "#ff000080"
    assert narrowed["colors"][0]["color_name"] == narrowed["color_name"] == "Signalrot"


@pytest.mark.asyncio
async def test_multicolor_keeps_alpha_and_names_per_position(entities, db_session):
    from app.services import filamentdb_contribution_service as svc

    fil_id = await _set_colors(db_session, entities, "#FF0000", "#00FF0080", "#123456")
    payload = (await svc.build(db_session, "filament", fil_id)).payload
    remote = _fdb_entry(payload, ("#FF000040", "A"), ("#00FF00", "B"), ("#654321", "C"))
    narrowed, _ = await _narrowed(db_session, fil_id, remote)
    assert [c["hex_code"] for c in narrowed["colors"]] == ["#ff000040", "#00ff0080", "#123456"]
    assert [c["color_name"] for c in narrowed["colors"]] == ["A", "B", "Farbe 3"]
    assert narrowed["hex_color"] == "#ff000040"


def test_remote_color_name_fallback_needs_unique_rgb():
    from app.services import filamentdb_contribution_service as svc

    remote = [{"hex": "#00ff00", "name": "G"}, {"hex": "#ff000040", "name": "R"}]
    assert svc._remote_color_name("#ff000080", 0, remote) == "R"
    remote.append({"hex": "#ff0000", "name": "R2"})
    assert svc._remote_color_name("#ff000080", 0, remote) is None
