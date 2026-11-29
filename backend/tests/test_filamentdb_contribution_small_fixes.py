"""Kleine Korrekturen der FilaMan-DB-Beiträge: Version, Sperren, Überarbeiten, Cache, 429, Liste, Aufräumen."""

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select, update

from app.api.v1 import filamentdb_contributions as contrib_api
from app.api.v1 import filamentdb_proxy
from app.core import fdb_http
from app.models import FilamentDBContribution, Manufacturer, User
from app.services import filamentdb_contrib_client as client_mod
from app.services import filamentdb_contribution_service as svc
from tests.test_filamentdb_contribution_fixes import _rows, _token_user_id  # noqa: F401
from tests.test_filamentdb_contributions import (  # noqa: F401
    BASE,
    TOKEN,
    TOKEN2,
    FakeDB,
    _bulk,
    _h,
    _isolated_key,
    _save_token,
    _submit,
    entities,
    fake_db,
)
from tests.test_rbac import _create_session  # noqa: F401


@pytest.fixture(autouse=True)
def _fresh_materials_cache():
    svc.clear_materials_cache()
    yield
    svc.clear_materials_cache()


def _wrap(fake, hook):
    """FakeDB-Handler, vor dem ``hook(request)`` eine eigene Antwort liefern darf."""

    def handler(request: httpx.Request) -> httpx.Response:
        own = hook(request)
        return own if own is not None else fake.handler(request)

    return httpx.MockTransport(handler)


# ─── 1. Version mitsenden ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_fdb_request_sends_user_agent_and_keeps_authorization(monkeypatch):
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={})

    monkeypatch.setattr(client_mod, "_TRANSPORT", httpx.MockTransport(handler))
    await client_mod.fdb_request("GET", "/token/whoami", token=TOKEN)
    await client_mod.fdb_request("GET", "/materials")
    assert seen[0].headers["user-agent"] == f"FilaMan/{fdb_http.installed_version()}"
    assert seen[0].headers["authorization"] == f"Bearer {TOKEN}"
    assert seen[1].headers["user-agent"].startswith("FilaMan/")
    assert "authorization" not in seen[1].headers


@pytest.mark.asyncio
async def test_proxy_get_sends_user_agent():
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"items": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        await filamentdb_proxy._proxy_get("/filaments", client=c)
    assert seen[0].headers["user-agent"].startswith("FilaMan/")
    assert str(seen[0].url).startswith(client_mod.api_url("/filaments"))


@pytest.mark.asyncio
async def test_logo_download_sends_user_agent_only_to_filamentdb(auth_client, db_session, monkeypatch, tmp_path):
    from app.api.v1 import filaments

    maker = Manufacturer(name="UA Maker")
    db_session.add(maker)
    await db_session.commit()
    agents: list[tuple[str, str | None]] = []

    async def get(self, url, **kwargs):
        agents.append((url, self.headers.get("user-agent")))
        return httpx.Response(200, content=b"png", request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    monkeypatch.setattr(filaments, "MANUFACTURER_LOGO_DIR", tmp_path)
    client, csrf = auth_client
    resp = await client.post(
        f"/api/v1/manufacturers/{maker.id}/download-logo", headers=_h(csrf), json={"slug": "ua-maker"}
    )
    assert resp.status_code == 200, resp.text
    (url, agent), = agents
    assert url.startswith(client_mod.settings.filamentdb_url.rstrip("/"))
    assert agent and agent.startswith("FilaMan/")
    bad = await client.post(
        f"/api/v1/manufacturers/{maker.id}/download-logo", headers=_h(csrf), json={"slug": "../../api/v1/x"}
    )
    assert bad.status_code == 422 and len(agents) == 1


@pytest.mark.asyncio
async def test_spool_image_proxy_sends_user_agent(monkeypatch):
    agents: list[str | None] = []
    orig = httpx.AsyncClient

    def handler(request):
        agents.append(request.headers.get("user-agent"))
        return httpx.Response(200, content=b"x", headers={"content-type": "image/png"})

    monkeypatch.setattr(
        filamentdb_proxy.httpx, "AsyncClient", lambda **kw: orig(transport=httpx.MockTransport(handler), **kw)
    )
    await filamentdb_proxy.proxy_spool_profile_image(None, "1.png")
    assert agents and agents[0].startswith("FilaMan/")


# ─── 2. Sperren, Doppelklick, parallel ────────────────────────────────────


@pytest.mark.asyncio
async def test_entity_lock_serializes_same_key_and_frees_memory():
    order: list[str] = []

    async def worker(name, key):
        async with svc.entity_lock(*key):
            order.append(f"{name}-in")
            await asyncio.sleep(0.01)
            order.append(f"{name}-out")

    await asyncio.gather(worker("a", ("filament", 1)), worker("b", ("filament", 1)), worker("c", ("filament", 2)))
    # a und b laufen nacheinander, c (anderer Schlüssel) ist nicht blockiert
    assert order.index("a-out") < order.index("b-in") or order.index("b-out") < order.index("a-in")
    assert svc._locks.get(asyncio.get_running_loop(), {}) == {}  # nichts bleibt hängen


@pytest.mark.asyncio
async def test_entity_lock_cleans_up_after_exception():
    with pytest.raises(RuntimeError):
        async with svc.entity_lock("manufacturer", 5):
            raise RuntimeError("x")
    assert svc._locks.get(asyncio.get_running_loop(), {}) == {}


def test_entity_lock_works_across_event_loops():
    async def use():
        async with svc.entity_lock("manufacturer", 1):
            await asyncio.sleep(0)

    asyncio.run(use())
    asyncio.run(use())  # neuer Loop, keine Bindung an den alten


@pytest.mark.asyncio
async def test_second_identical_submit_returns_existing_row(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    first = await _submit(client, csrf, "manufacturer", entities["mfr"].id)
    second = await _submit(client, csrf, "manufacturer", entities["mfr"].id)
    assert first.status_code == second.status_code == 200
    assert second.json()["id"] == first.json()["id"]
    assert second.json()["remote_submission_id"] == first.json()["remote_submission_id"]
    assert len(fake_db.sent("POST", "/contribute")) == 1  # nicht noch einmal gesendet

    # Geänderte Werte: wie bisher erneut senden.
    entities["mfr"].name = "Acme neu"
    await db_session.commit()
    third = await _submit(client, csrf, "manufacturer", entities["mfr"].id)
    assert third.status_code == 200
    assert len(fake_db.sent("POST", "/contribute")) == 2


@pytest.mark.asyncio
async def test_integrity_error_on_new_row_is_409_already_submitted(
    auth_client, fake_db, entities, db_session, monkeypatch
):
    client, csrf = auth_client
    await _save_token(client, csrf)
    db_session.add(
        FilamentDBContribution(entity_type="manufacturer", local_id=entities["mfr"].id, status="error")
    )
    await db_session.commit()

    async def no_row(db, entity_type, local_id):  # der zweite Worker sieht die Zeile noch nicht
        return None

    monkeypatch.setattr(svc, "get_row", no_row)
    resp = await _submit(client, csrf, "manufacturer", entities["mfr"].id)
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "already_submitted"
    assert fake_db.sent("POST", "/contribute") == []


@pytest.mark.asyncio
async def test_advance_waiting_skips_row_that_is_no_longer_waiting(db_session, entities, fake_db, monkeypatch):
    user = User(email="w@example.com", password_hash="x", display_name="W")
    db_session.add(user)
    await db_session.flush()
    row = FilamentDBContribution(
        entity_type="manufacturer", local_id=entities["mfr"].id, status="waiting", created_by=user.id
    )
    db_session.add(row)
    await db_session.commit()
    sent = []

    async def fake_send(*args, **kwargs):
        sent.append(1)

    monkeypatch.setattr(svc, "_send_or_wait", fake_send)

    @asynccontextmanager
    async def racing_lock(entity_type, local_id):
        # Zwischen Auswahl und Sperre hat ein anderer Worker die Zeile gesendet.
        await db_session.execute(
            update(FilamentDBContribution).where(FilamentDBContribution.id == row.id).values(status="pending")
        )
        yield

    monkeypatch.setattr(svc, "entity_lock", racing_lock)
    await svc.advance_waiting(db_session, TOKEN, user.id)
    assert sent == []


@pytest.mark.asyncio
async def test_advance_waiting_sends_row_that_still_waits(db_session, entities, fake_db, monkeypatch):
    user = User(email="w2@example.com", password_hash="x", display_name="W")
    db_session.add(user)
    await db_session.flush()
    db_session.add(
        FilamentDBContribution(
            entity_type="manufacturer", local_id=entities["mfr"].id, status="waiting", created_by=user.id
        )
    )
    await db_session.commit()
    await svc.advance_waiting(db_session, TOKEN, user.id)
    assert len(fake_db.sent("POST", "/contribute")) == 1


# ─── 3. changes_requested überarbeiten ────────────────────────────────────


@pytest.mark.asyncio
async def test_resend_of_own_changes_requested_row_sends_replaces_submission_id(
    auth_client, fake_db, entities, db_session
):
    client, csrf = auth_client
    await _save_token(client, csrf)
    user_id = await _token_user_id(db_session)
    db_session.add(
        FilamentDBContribution(
            entity_type="manufacturer",
            local_id=entities["mfr"].id,
            status="changes_requested",
            remote_submission_id=77,
            created_by=user_id,
        )
    )
    await db_session.commit()
    resp = await _submit(client, csrf, "manufacturer", entities["mfr"].id)
    assert resp.status_code == 200, resp.text
    body = fake_db.sent("POST", "/contribute")[0]
    assert body["replaces_submission_id"] == 77
    assert resp.json()["status"] == "pending"


@pytest.mark.asyncio
async def test_normal_first_submit_has_no_replaces_field(auth_client, fake_db, entities):
    client, csrf = auth_client
    await _save_token(client, csrf)
    await _submit(client, csrf, "manufacturer", entities["mfr"].id)
    assert "replaces_submission_id" not in fake_db.sent("POST", "/contribute")[0]


@pytest.mark.asyncio
async def test_foreign_changes_requested_row_never_sends_replaces(
    auth_client, normal_user, fake_db, entities, db_session
):
    client, csrf = auth_client
    await _save_token(client, csrf)
    owner_id = await _token_user_id(db_session)
    db_session.add(
        FilamentDBContribution(
            entity_type="manufacturer",
            local_id=entities["mfr"].id,
            status="changes_requested",
            remote_submission_id=77,
            created_by=owner_id,
        )
    )
    await db_session.commit()
    client_b, csrf_b = await _create_session(client, db_session, normal_user.id)
    await client_b.put(f"{BASE}/token", json={"token": TOKEN2}, headers=_h(csrf_b))
    resp = await _submit(client_b, csrf_b, "manufacturer", entities["mfr"].id)
    assert resp.status_code == 200, resp.text
    assert "replaces_submission_id" not in fake_db.sent("POST", "/contribute")[0]


# ─── 4. Profilsuche ohne Token wiederholen ────────────────────────────────


@pytest.mark.asyncio
async def test_profile_search_retries_without_token_when_token_invalid(
    auth_client, fake_db, db_session, monkeypatch
):
    client, csrf = auth_client
    await _save_token(client, csrf)
    calls: list[str | None] = []

    def hook(request):
        if request.url.path.endswith("/print-profiles"):
            auth = request.headers.get("authorization")
            calls.append(auth)
            if auth:
                return httpx.Response(401, json={"detail": {"code": "invalid_token", "message": "no"}})
        return None

    monkeypatch.setattr(client_mod, "_TRANSPORT", _wrap(fake_db, hook))
    resp = await client.get(f"{BASE}/print-profiles", params={"filament_id": 1})
    assert resp.status_code == 200, resp.text
    assert resp.json()["items"][0]["is_own"] is False
    assert calls == [f"Bearer {TOKEN}", None]


@pytest.mark.asyncio
async def test_profile_search_other_errors_are_not_retried(auth_client, fake_db, monkeypatch):
    client, csrf = auth_client
    await _save_token(client, csrf)
    calls: list[int] = []

    def hook(request):
        if request.url.path.endswith("/print-profiles"):
            calls.append(1)
            return httpx.Response(500, json={"detail": {"code": "boom", "message": "x"}})
        return None

    monkeypatch.setattr(client_mod, "_TRANSPORT", _wrap(fake_db, hook))
    resp = await client.get(f"{BASE}/print-profiles", params={"filament_id": 1})
    assert resp.status_code == 500 and len(calls) == 1


# ─── 5. shown_matches ─────────────────────────────────────────────────────


def test_clean_shown_matches_reduces_and_limits():
    raw = (
        [{"type": "manufacturer", "id": i, "score": 0.5, "evil": {"x": 1}, "label": "L"} for i in range(1, 30)]
        + [{"type": 5, "id": 1, "score": 1}]
    )
    cleaned = svc._clean_shown_matches(raw)
    assert len(cleaned) == 20
    assert set(cleaned[0]) == {"type", "id", "score"}
    bad = [
        "x",
        {"type": "m", "id": True, "score": 1},
        {"type": "m", "id": 1, "score": "1"},
        {"type": ["m"], "id": 1, "score": 1},
        {"type": "m", "id": 1},
        {"type": "m", "id": 2, "score": 1},
    ]
    assert svc._clean_shown_matches(bad) == [{"type": "m", "id": 2, "score": 1.0}]
    assert svc._clean_shown_matches(None) == []


@pytest.mark.asyncio
async def test_submit_forwards_only_cleaned_shown_matches(auth_client, fake_db, entities):
    client, csrf = auth_client
    await _save_token(client, csrf)
    shown = [{"type": "manufacturer", "id": 3, "score": 0.7, "secret": "x"}, {"type": "m", "id": "bad", "score": 1}]
    resp = await _submit(client, csrf, "manufacturer", entities["mfr"].id, shown_matches=shown)
    assert resp.status_code == 200, resp.text
    assert fake_db.sent("POST", "/contribute")[0]["shown_matches"] == [
        {"type": "manufacturer", "id": 3, "score": 0.7}
    ]


# ─── 6. Materialliste cachen ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_materials_are_cached_and_errors_are_not(fake_db):
    assert await svc._resolve_material_id("PLA") == 5
    assert await svc._resolve_material_id("pla") == 5
    assert len(fake_db.sent("GET", "/materials")) == 1

    # Unbekanntes Material (new_material-Fall) ist ein normaler Treffer der gecachten Liste.
    assert await svc._resolve_material_id("Exotic") is None
    assert len(fake_db.sent("GET", "/materials")) == 1

    svc.clear_materials_cache()
    fake_db.fail["GET /materials"] = (500, {"code": "boom", "message": "x"})
    with pytest.raises(client_mod.FilamentDBError):
        await svc._resolve_material_id("PLA")
    del fake_db.fail["GET /materials"]
    assert await svc._resolve_material_id("PLA") == 5  # der Fehler wurde nicht gecacht


@pytest.mark.asyncio
async def test_materials_cache_expires(fake_db, monkeypatch):
    await svc._resolve_material_id("PLA")
    monkeypatch.setattr(svc, "_MATERIALS_TTL", 0.0)
    await svc._resolve_material_id("PLA")
    assert len(fake_db.sent("GET", "/materials")) == 2


# ─── 7. 429 ───────────────────────────────────────────────────────────────


def test_429_without_code_maps_to_rate_limited():
    resp = httpx.Response(429, json={"error": "Rate limit exceeded"}, headers={"retry-after": "7"})
    err = client_mod._error_from_response(resp)
    assert err.status_code == 429 and err.code == "filamentdb_rate_limited"
    assert err.retry_after == 7.0
    assert err.to_http().detail["code"] == "filamentdb_rate_limited"
    own = client_mod._error_from_response(
        httpx.Response(429, json={"detail": {"code": "daily_limit_reached", "message": "m"}})
    )
    assert own.code == "daily_limit_reached" and own.retry_after is None


def test_rate_limit_is_transient():
    assert svc.is_transient_error(client_mod.FilamentDBError(429, "filamentdb_rate_limited", "x"))
    assert svc.is_transient_error(client_mod.FilamentDBError(400, "filamentdb_rate_limited", "x"))


async def _three_manufacturers(db_session):
    mfrs = [Manufacturer(name=f"RL {i}") for i in range(3)]
    db_session.add_all(mfrs)
    await db_session.commit()
    return [m.id for m in mfrs]


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_after,expected", [("2", 2.0), ("60", 10.0), (None, 1.0)])
async def test_bulk_check_waits_for_retry_after_once(
    auth_client, fake_db, db_session, monkeypatch, retry_after, expected
):
    client, csrf = auth_client
    await _save_token(client, csrf)
    ids = (await _three_manufacturers(db_session))[:1]
    calls: list[int] = []
    waits: list[float] = []

    async def fake_sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(svc.asyncio, "sleep", fake_sleep)

    def hook(request):
        if request.url.path.endswith("/contribute/check"):
            calls.append(1)
            if len(calls) == 1:
                headers = {"retry-after": retry_after} if retry_after else {}
                return httpx.Response(429, json={"error": "Rate limit"}, headers=headers)
        return None

    monkeypatch.setattr(client_mod, "_TRANSPORT", _wrap(fake_db, hook))
    resp = await _bulk(client, csrf, ids=ids)
    assert resp.status_code == 200, resp.text
    assert waits == [expected] and len(calls) == 2
    assert resp.json()["items"][0]["category"] == "none"


@pytest.mark.asyncio
async def test_bulk_check_first_item_rate_limited_aborts_with_code(auth_client, fake_db, db_session, monkeypatch):
    client, csrf = auth_client
    await _save_token(client, csrf)
    ids = await _three_manufacturers(db_session)

    async def fake_sleep(seconds):
        pass

    monkeypatch.setattr(svc.asyncio, "sleep", fake_sleep)
    calls: list[int] = []

    def hook(request):
        if request.url.path.endswith("/contribute/check"):
            calls.append(1)
            return httpx.Response(429, json={"error": "Rate limit"})
        return None

    monkeypatch.setattr(client_mod, "_TRANSPORT", _wrap(fake_db, hook))
    resp = await _bulk(client, csrf, ids=ids)
    assert resp.status_code == 429
    assert resp.json()["detail"]["code"] == "filamentdb_rate_limited"
    assert len(calls) == 2  # ein Versuch + ein Wiederholen, dann Abbruch


@pytest.mark.asyncio
async def test_bulk_check_marks_rest_after_rate_limit(auth_client, fake_db, db_session, monkeypatch):
    client, csrf = auth_client
    await _save_token(client, csrf)
    ids = await _three_manufacturers(db_session)

    async def fake_sleep(seconds):
        pass

    monkeypatch.setattr(svc.asyncio, "sleep", fake_sleep)
    calls: list[int] = []

    def hook(request):
        if request.url.path.endswith("/contribute/check"):
            calls.append(1)
            if len(calls) > 1:
                return httpx.Response(429, json={"error": "Rate limit"})
        return None

    monkeypatch.setattr(client_mod, "_TRANSPORT", _wrap(fake_db, hook))
    resp = await _bulk(client, csrf, ids=ids)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["rate_limited"] is True
    cats = [i["category"] for i in data["items"]]
    assert cats == ["none", "blocked", "blocked"]
    assert all(i["blockers"][0]["code"] == "filamentdb_rate_limited" for i in data["items"][1:])
    assert len(calls) == 3  # der dritte Eintrag wurde gar nicht erst geprüft
    assert data["counts"]["blocked"] == 2


# ─── 8. Liste: total, Namen gesammelt ─────────────────────────────────────


@pytest.mark.asyncio
async def test_list_reports_total_when_truncated(auth_client, fake_db, db_session, monkeypatch):
    client, csrf = auth_client
    await _save_token(client, csrf)
    user_id = await _token_user_id(db_session)
    db_session.add_all(
        FilamentDBContribution(entity_type="filament", local_id=500 + i, status="pending", created_by=user_id)
        for i in range(3)
    )
    await db_session.commit()
    full = (await client.get(f"{BASE}/contributions")).json()
    assert full["total"] == 3 and len(full["items"]) == 3
    assert full["items"][0]["created_by_name"]

    monkeypatch.setattr(contrib_api, "_LIST_LIMIT", 2)
    cut = (await client.get(f"{BASE}/contributions")).json()
    assert len(cut["items"]) == 2 and cut["total"] == 3
    assert "all_users" in cut


@pytest.mark.asyncio
async def test_user_labels_are_loaded_in_one_query(db_session):
    a = User(email="a@example.com", password_hash="x", display_name="Anna")
    b = User(email="b@example.com", password_hash="x")
    db_session.add_all([a, b])
    await db_session.commit()
    labels = await svc.user_labels(db_session, {a.id, b.id, None})
    assert labels == {a.id: "Anna", b.id: "b@example.com"}
    assert await svc.user_labels(db_session, {None}) == {}


# ─── 9. Hängende Zeilen ───────────────────────────────────────────────────


def _old():
    return datetime.now(UTC) - timedelta(days=15)


@pytest.mark.asyncio
async def test_old_pending_rows_unknown_to_server_become_error(auth_client, fake_db, db_session, monkeypatch):
    client, csrf = auth_client
    await _save_token(client, csrf)
    user_id = await _token_user_id(db_session)
    db_session.add_all(
        [
            # alt, ohne Remote-ID
            FilamentDBContribution(
                entity_type="filament", local_id=601, status="pending", created_by=user_id, created_at=_old()
            ),
            # jung, ohne Remote-ID: bleibt
            FilamentDBContribution(entity_type="filament", local_id=602, status="pending", created_by=user_id),
            # alt, Server kennt die ID nicht
            FilamentDBContribution(
                entity_type="filament",
                local_id=603,
                status="pending",
                remote_submission_id=9001,
                created_by=user_id,
                created_at=_old(),
            ),
            # jung, Server kennt die ID nicht: bleibt
            FilamentDBContribution(
                entity_type="filament", local_id=604, status="pending", remote_submission_id=9002, created_by=user_id
            ),
            # alt, aber der Server kennt sie: normaler Ablauf
            FilamentDBContribution(
                entity_type="filament",
                local_id=605,
                status="pending",
                remote_submission_id=9003,
                created_by=user_id,
                created_at=_old(),
            ),
        ]
    )
    await db_session.commit()

    def hook(request):
        if request.url.path.endswith("/me/submissions"):
            return httpx.Response(200, json=[{"submission_id": 9003, "status": "in_review"}])
        return None

    monkeypatch.setattr(client_mod, "_TRANSPORT", _wrap(fake_db, hook))
    resp = await client.post(f"{BASE}/contributions/refresh", headers=_h(csrf))
    assert resp.status_code == 200, resp.text
    rows = {r.local_id: r for r in await _rows(db_session)}
    assert rows[601].status == "error" and rows[601].last_error == svc.STALE_ERROR
    assert rows[602].status == "pending"
    assert rows[603].status == "error" and rows[603].last_error == svc.STALE_ERROR
    assert rows[604].status == "pending"
    assert rows[605].status == "pending" and rows[605].last_error is None


@pytest.mark.asyncio
async def test_failed_submission_query_never_expires_rows(auth_client, fake_db, db_session, monkeypatch):
    client, csrf = auth_client
    await _save_token(client, csrf)
    user_id = await _token_user_id(db_session)
    db_session.add(
        FilamentDBContribution(
            entity_type="filament",
            local_id=611,
            status="pending",
            remote_submission_id=9010,
            created_by=user_id,
            created_at=_old(),
        )
    )
    await db_session.commit()

    def hook(request):
        if request.url.path.endswith("/me/submissions"):
            return httpx.Response(500, json={"detail": {"code": "boom", "message": "x"}})
        return None

    monkeypatch.setattr(client_mod, "_TRANSPORT", _wrap(fake_db, hook))
    await client.post(f"{BASE}/contributions/refresh", headers=_h(csrf))
    assert (await _rows(db_session))[0].status == "pending"


# ─── 10. Geleerte Werte eigener veröffentlichter Profile ──────────────────


@pytest.mark.asyncio
async def test_cleared_profile_fields_are_sent_as_null_on_update(auth_client, fake_db, entities, db_session):
    client, csrf = auth_client
    await _save_token(client, csrf)
    entities["mfr"].custom_fields = {"filamentdb_id": 7}
    entities["fil"].custom_fields = {"filamentdb_id": 9}
    entities["profile"].filamentdb_printer_model_id = 3
    await db_session.commit()
    first = await _submit(client, csrf, "print_profile", entities["profile"].id)
    remote_id = first.json()["remote_entity_id"]
    # Erstveröffentlichung: leere Felder fehlen (kein null)
    assert "material_notes" in fake_db.sent("POST", "/contribute")[0]["data"]
    assert "retraction_mm" not in fake_db.sent("POST", "/contribute")[0]["data"]

    entities["profile"].material_notes = None
    entities["profile"].build_plate = ""
    await db_session.commit()
    second = await _submit(client, csrf, "print_profile", entities["profile"].id)
    assert second.status_code == 200, second.text
    put = fake_db.sent("PUT", f"/print-profiles/{remote_id}")[0]
    assert put["material_notes"] is None and put["build_plate"] is None
    assert put["retraction_mm"] is None  # nie gesetzt = ebenfalls leer: null ist hier unschädlich
    assert put["nozzle_diameter_mm"] == 0.4  # Pflichtfeld bleibt gesetzt, nie null
    assert put["nozzle_temp_c"] == 215
    assert put["filament_id"] == 9 and put["printer_model_id"] == 3


@pytest.mark.asyncio
async def test_update_build_never_nulls_required_fields(db_session, entities):
    entities["fil"].custom_fields = {"filamentdb_id": 9}
    entities["profile"].filamentdb_printer_model_id = 3
    db_session.add(
        FilamentDBContribution(
            entity_type="print_profile",
            local_id=entities["profile"].id,
            status="published",
            remote_entity_id=44,
        )
    )
    await db_session.commit()
    b = await svc.build(db_session, "print_profile", entities["profile"].id)
    assert b.mode == "update"
    for name in ("nozzle_diameter_mm", "filament_id", "printer_model_id"):
        assert b.payload[name] is not None
    nulls = {k for k, v in b.payload.items() if v is None}
    assert nulls <= set(svc.PROFILE_FIELDS) - {"nozzle_diameter_mm"} and nulls

    # Im CREATE-Modus bleibt es beim bisherigen Payload ohne null.
    entities["profile"].filamentdb_printer_model_id = 3
    row = await svc.get_row(db_session, "print_profile", entities["profile"].id)
    row.status = "error"
    await db_session.commit()
    created = await svc.build(db_session, "print_profile", entities["profile"].id)
    assert created.mode == "create" and None not in created.payload.values()


# ─── 11. Zusatzfelder im Check-Treffer ────────────────────────────────────


def test_bulk_matches_pass_server_detail_fields_through():
    raw = [
        {
            "type": "filament",
            "id": 5,
            "label": "Acme PLA",
            "score": 0.9,
            "manufacturer": "Acme",
            "material": "PLA",
            "color_name": "Rot",
            "hex_color": "#ff0000",
            "diameter_mm": 1.75,
            "nested": {"x": 1},
            "flag": True,
        }
    ]
    (match,) = svc._bulk_matches(raw)
    assert match["details"] == {
        "manufacturer": "Acme",
        "material": "PLA",
        "color_name": "Rot",
        "hex_color": "#ff0000",
        "diameter_mm": 1.75,
    }
