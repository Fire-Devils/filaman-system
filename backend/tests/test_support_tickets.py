"""Support tickets: ownership, sending, drafts, sync, key handling, backup (docs/support-messages.md)."""

import base64
import io
import json
import re
import stat
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from PIL import Image
from sqlalchemy import select, update

from app.core import app_secret, fdb_http
from app.models import (
    AppSettings,
    SupportAttachment,
    SupportMessage,
    SupportSender,
    SupportState,
    SupportTicket,
)
from app.services import filamentdb_contrib_client as client_mod
from app.services import support_service as svc
from tests.test_rbac import _create_session, viewer_auth_client, viewer_user  # noqa: F401

BASE = "/api/v1/support"
CSRF_COOKIE_HEADER = "X-CSRF-Token"
KEY_RE = re.compile(r"^[A-Za-z0-9_-]{43}\Z")


def _png(size=(8, 8)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (200, 30, 30)).save(buf, "PNG")
    return buf.getvalue()


class FakeSupportDB:
    """Stand-in for the FilaMan-DB support API (no network, ever)."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.tickets: dict[int, dict] = {}
        self.fail_with: httpx.Response | Exception | None = None
        self.deleted: list[int] = []
        self.next_id = 100
        self.seen_keys: set[str] = set()

    def _now(self):
        return datetime.now(UTC).isoformat()

    def payloads(self, method="POST", suffix="/tickets"):
        out = []
        for req in self.requests:
            if req.method == method and req.url.path.endswith(suffix):
                body = req.content.decode("utf-8", "replace")
                match = re.search(r'name="payload"\r\n\r\n(.*?)\r\n--', body, re.S)
                out.append(json.loads(match.group(1)) if match else None)
        return out

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.url.host == "fdb.test", "request must go to the local fake only"
        self.seen_keys.add(request.headers.get("x-filaman-support-key", ""))
        if self.fail_with is not None:
            if isinstance(self.fail_with, Exception):
                raise self.fail_with
            return self.fail_with
        path = request.url.path.removeprefix("/api/v1/support")
        if request.method == "POST" and path == "/tickets":
            payload = self.payloads_of(request)
            existing = next((t for t in self.tickets.values() if t["client_ref"] == payload["client_ref"]), None)
            if existing:
                return httpx.Response(200, json=existing)
            self.next_id += 1
            ticket = {
                "id": self.next_id,
                "client_ref": payload["client_ref"],
                "type": payload["type"],
                "status": "new",
                "title": payload["title"],
                "has_log": "log" in payload,
                "fixed_in_version": None,
                "created_at": self._now(),
                "updated_at": self._now(),
                "closed_at": None,
                "attachments": [{"id": 7, "content_type": "image/png", "size": 10, "width": 8, "height": 8}]
                if b"screenshots" in request.content
                else [],
                "messages": [],
            }
            if b'name="data_file"' in request.content:
                ticket["data_files"] = [{"id": 8, "kind": "data_file", "filename": "dbg.json", "size_bytes": 5}]
            self.tickets[ticket["id"]] = ticket
            return httpx.Response(201, json=ticket)
        match = re.fullmatch(r"/tickets/(\d+)/messages", path)
        if request.method == "POST" and match:
            ticket = self.tickets[int(match.group(1))]
            payload = self.payloads_of(request)
            if not any(m["client_ref"] == payload["client_ref"] for m in ticket["messages"]):
                ticket["messages"].append(
                    {"id": len(ticket["messages"]) + 1, "client_ref": payload["client_ref"], "author": "sender",
                     "body": payload["body"], "created_at": self._now(),
                     "attachments": [],
                     "data_files": [{"id": 9, "kind": "data_file", "filename": "dbg.json", "size_bytes": 5}]
                     if b'name="data_file"' in request.content else []}
                )
            return httpx.Response(201, json=ticket)
        match = re.fullmatch(r"/tickets/(\d+)/close", path)
        if request.method == "POST" and match:
            ticket = self.tickets[int(match.group(1))]
            ticket["status"] = "done"
            return httpx.Response(200, json=ticket)
        match = re.fullmatch(r"/tickets/(\d+)", path)
        if request.method == "DELETE" and match:
            self.deleted.append(int(match.group(1)))
            return httpx.Response(204)
        if request.method == "GET" and path == "/tickets":
            return httpx.Response(
                200,
                json={"tickets": list(self.tickets.values()), "deleted_ids": self.deleted_ids if hasattr(self, "deleted_ids") else [],
                      "has_more": False, "server_time": self._now()},
            )
        match = re.fullmatch(r"/tickets/(\d+)/attachments/(\d+)", path)
        if request.method == "GET" and match:
            if match.group(2) in ("8", "9"):
                return httpx.Response(200, content=b'{"a":1}', headers={"content-type": "application/json"})
            return httpx.Response(200, content=_png(), headers={"content-type": "image/png"})
        return httpx.Response(404, json={"detail": {"code": "support_ticket_not_found", "message": "x"}})

    @staticmethod
    def payloads_of(request: httpx.Request) -> dict:
        body = request.content.decode("utf-8", "replace")
        match = re.search(r'name="payload"\r\n\r\n(.*?)\r\n--', body, re.S)
        assert match, "payload must be sent as multipart field"
        return json.loads(match.group(1))


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(app_secret, "DATA_DIR", tmp_path)
    monkeypatch.setattr(svc.app_config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(svc.app_config.settings, "filamentdb_url", "https://fdb.test")
    monkeypatch.delenv("FILAMAN_ENC_KEY", raising=False)
    monkeypatch.setattr(client_mod, "_TRANSPORT", None)
    monkeypatch.setattr(fdb_http, "_instance_id", None)

    async def fake_log(db, browser_errors=None):
        return "===== App-Log =====\nfine\n"

    monkeypatch.setattr(svc, "collect_support_log", fake_log)


@pytest.fixture
def fake(monkeypatch):
    f = FakeSupportDB()
    monkeypatch.setattr(client_mod, "_TRANSPORT", httpx.MockTransport(f.handler))
    return f


def _h(csrf):
    return {CSRF_COOKIE_HEADER: csrf}


async def _create(client, csrf, payload=None, files=None):
    body = {
        "type": "bug",
        "title": "Drucker bricht ab",
        "body": "Der Drucker bricht nach zehn Minuten den Druck ab, jedes Mal.",
        "steps": "1. Druck starten\n2. warten",
        "sender_name": "Max",
        "language": "de",
        "logs_confirmed": True,
        "browser_errors": [{"kind": "error", "message": "boom"}],
    }
    body.update(payload or {})
    return await client.post(
        f"{BASE}/tickets",
        data={"payload": json.dumps(body)},
        files=[("screenshots", (f"s{i}.png", f, "image/png")) for i, f in enumerate(files or [])] or None,
        headers=_h(csrf),
    )


# ─── sending ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_bug_sends_headers_payload_and_log(auth_client, fake, db_session):
    client, csrf = auth_client
    resp = await _create(client, csrf, files=[_png()])
    assert resp.status_code == 201, resp.text
    ticket = resp.json()
    assert ticket["status"] == "new" and not ticket["is_draft"] and ticket["send_error"] is None
    req = fake.requests[0]
    assert req.headers["x-filaman-instance"] == await db_session.scalar(select(AppSettings.instance_id))
    assert KEY_RE.match(req.headers["x-filaman-support-key"])
    payload = fake.payloads()[0]
    assert re.fullmatch(r"[0-9a-f]{32}", payload["sender_ref"])
    assert payload["log"].startswith("===== App-Log")
    assert payload["logs_confirmed_at"]
    assert payload["context"]["filaman_version"]
    # local draft files are replaced by the remote attachment
    assert not list((svc.attachments_dir()).glob("*")) if svc.attachments_dir().exists() else True
    detail = (await client.get(f"{BASE}/tickets/{ticket['id']}")).json()
    assert detail["attachments"][0]["url"].endswith(f"/attachments/{detail['attachments'][0]['id']}")


@pytest.mark.asyncio
async def test_bug_needs_steps_confirmation_and_question_needs_handbook(auth_client, fake):
    client, csrf = auth_client
    assert (await _create(client, csrf, {"logs_confirmed": False})).json()["detail"]["code"] == "log_confirmation_required"
    assert (await _create(client, csrf, {"steps": ""})).json()["detail"]["code"] == "steps_required"
    resp = await _create(client, csrf, {"type": "question", "steps": None})
    assert resp.json()["detail"]["code"] == "handbook_key_required"
    assert fake.requests == []
    ok = await _create(client, csrf, {"type": "question", "handbook_key": "spools/overview", "steps": None})
    assert ok.status_code == 201
    sent = fake.payloads()[0]
    assert sent["handbook_key"] == "spools/overview" and "log" not in sent


@pytest.mark.asyncio
async def test_page_and_request_id_are_sanitized_into_context(auth_client, fake):
    client, csrf = auth_client
    await _create(
        client,
        csrf,
        {"page": "/spools/123/edit?token=secret#x", "request_id": "abc-123"},
    )
    ctx = fake.payloads()[0]["context"]
    assert ctx["page"] == "/spools/:id/edit" and ctx["request_id"] == "abc-123"
    await _create(client, csrf, {"page": "javascript:alert(1)", "request_id": "bad id!"})
    ctx = fake.payloads()[1]["context"]
    assert "page" not in ctx and "request_id" not in ctx


@pytest.mark.asyncio
async def test_draft_is_kept_and_retried_with_same_client_ref(auth_client, fake, db_session):
    client, csrf = auth_client
    fake.fail_with = httpx.ConnectError("down")
    resp = await _create(client, csrf, files=[_png()])
    assert resp.status_code == 201
    draft = resp.json()
    assert draft["is_draft"] and draft["status"] == "draft"
    assert draft["send_error"]["code"] == "support_unreachable"
    files = list(svc.attachments_dir().glob("*"))
    assert len(files) == 1 and stat.S_IMODE(files[0].stat().st_mode) == 0o600
    row = await db_session.scalar(select(SupportTicket))
    assert row.browser_errors == [{"kind": "error", "message": "boom"}]
    first_ref = row.client_ref

    fake.fail_with = httpx.Response(429, headers={"retry-after": "30"}, json={"detail": {"code": "daily_limit", "message": "m"}})
    again = (await client.post(f"{BASE}/tickets/{draft['id']}/resend", headers=_h(csrf))).json()
    assert again["is_draft"] and again["send_error"]["retry_after"] == 30

    fake.fail_with = None
    done = (await client.post(f"{BASE}/tickets/{draft['id']}/resend", headers=_h(csrf))).json()
    assert not done["is_draft"] and done["send_error"] is None
    sent_refs = [p["client_ref"] for p in fake.payloads()]
    assert sent_refs == [first_ref] * 3  # every attempt, also the successful one, uses the same client_ref
    assert list(svc.attachments_dir().glob("*")) == []
    db_session.expire_all()
    assert (await db_session.scalar(select(SupportTicket))).browser_errors is None


@pytest.mark.asyncio
async def test_log_failure_sends_nothing(auth_client, fake, monkeypatch):
    client, csrf = auth_client

    async def boom(db, browser_errors=None):
        raise RuntimeError("masking failed")

    monkeypatch.setattr(svc, "collect_support_log", boom)
    resp = (await _create(client, csrf)).json()
    assert resp["is_draft"] and resp["send_error"]["code"] == "support_log_failed"
    assert fake.requests == []


@pytest.mark.asyncio
async def test_key_invalid_is_clear_and_never_401(auth_client, fake, db_session):
    client, csrf = auth_client
    fake.fail_with = httpx.Response(403, json={"detail": {"code": "support_key_invalid", "message": "no"}})
    draft = (await _create(client, csrf)).json()
    before = await db_session.scalar(select(AppSettings.instance_id))
    assert before
    assert draft["send_error"]["code"] == "support_key_invalid"
    fake.fail_with = None
    ticket = (await client.post(f"{BASE}/tickets/{draft['id']}/resend", headers=_h(csrf))).json()
    assert not ticket["is_draft"]
    fake.fail_with = httpx.Response(403, json={"detail": {"code": "support_key_invalid", "message": "no"}})
    closing = await client.post(f"{BASE}/tickets/{draft['id']}/close", headers=_h(csrf))
    assert closing.status_code == 409 and closing.json()["detail"]["code"] == "support_key_invalid"
    fake.fail_with = httpx.Response(401, json={"detail": "nope"})
    for call in (
        client.post(f"{BASE}/tickets/{draft['id']}/close", headers=_h(csrf)),
        client.post(f"{BASE}/sync", headers=_h(csrf)),
        client.delete(f"{BASE}/tickets/{draft['id']}", headers=_h(csrf)),
    ):
        response = await call
        assert response.status_code != 401, response.text
    # no automatic new ID
    assert await db_session.scalar(select(AppSettings.instance_id)) == before


@pytest.mark.asyncio
async def test_429_retry_after_is_passed_on(auth_client, fake):
    client, csrf = auth_client
    draft = (await _create(client, csrf)).json()
    fake.fail_with = httpx.Response(429, headers={"retry-after": "42"}, json={"error": "limit"})
    response = await client.post(f"{BASE}/tickets/{draft['id']}/close", headers=_h(csrf))
    assert response.status_code == 429
    assert response.headers["retry-after"] == "42"
    assert response.json()["detail"]["retry_after"] == 42


# ─── ownership ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_foreign_tickets_are_404_also_for_admins(auth_client, fake, db_session, normal_user, admin_user):
    client, csrf = auth_client  # admin creates a ticket
    ticket = (await _create(client, csrf, files=[_png()])).json()
    att = (await client.get(f"{BASE}/tickets/{ticket['id']}")).json()["attachments"][0]
    # another user
    client, csrf2 = await _create_session(client, db_session, normal_user.id)
    assert (await client.get(f"{BASE}/tickets")).json()["items"] == []
    n = len(fake.requests)
    for method, path, kwargs in (
        ("get", f"/tickets/{ticket['id']}", {}),
        ("post", f"/tickets/{ticket['id']}/close", {"headers": _h(csrf2)}),
        ("post", f"/tickets/{ticket['id']}/resend", {"headers": _h(csrf2)}),
        ("post", f"/tickets/{ticket['id']}/read", {"headers": _h(csrf2)}),
        ("delete", f"/tickets/{ticket['id']}", {"headers": _h(csrf2)}),
        ("delete", f"/tickets/{ticket['id']}/messages/1", {"headers": _h(csrf2)}),
        ("get", f"/tickets/{ticket['id']}/attachments/{att['id']}", {}),
        ("post", f"/tickets/{ticket['id']}/messages", {"headers": _h(csrf2), "data": {"payload": json.dumps({"body": "hallo hallo"})}}),
    ):
        response = await getattr(client, method)(BASE + path, **kwargs)
        assert response.status_code == 404, (path, response.status_code)
    assert len(fake.requests) == n  # nothing reached the FilaMan-DB
    # and the admin cannot see it from a user's list either way
    client, _ = await _create_session(client, db_session, admin_user.id)
    assert len((await client.get(f"{BASE}/tickets")).json()["items"]) == 1


@pytest.mark.asyncio
async def test_unauthenticated_and_non_session_are_refused(client, db_session):
    assert (await client.get(f"{BASE}/tickets")).status_code == 401
    from fastapi import HTTPException
    from starlette.requests import Request

    from app.api.v1.support import support_user
    from app.core.security import Principal

    for principal in (Principal(auth_type="api_key"), Principal(auth_type="device", device_id=1)):
        request = Request({"type": "http", "headers": [], "state": {}})
        request.state.principal = principal
        with pytest.raises(HTTPException) as exc:
            await support_user(request, db_session)
        assert exc.value.status_code == 403


async def _api_key_headers(db_session, user_id):
    from app.core.security import generate_token_secret, hash_token
    from app.models import UserApiKey

    secret = generate_token_secret()
    key = UserApiKey(user_id=user_id, name="app", key_hash=hash_token(secret))
    db_session.add(key)
    await db_session.commit()
    await db_session.refresh(key)
    return {"Authorization": f"ApiKey uak.{key.id}.{secret}"}


@pytest.mark.asyncio
async def test_user_api_key_can_use_support(client, viewer_user, admin_user, db_session, fake):
    headers = await _api_key_headers(db_session, viewer_user.id)
    assert (await client.get(f"{BASE}/status", headers=headers)).status_code == 200
    body = {"type": "feedback", "title": "Per API-Key", "body": "Ticket aus der App per API-Key.", "logs_confirmed": True}
    resp = await client.post(f"{BASE}/tickets", data={"payload": json.dumps(body)}, headers=headers)
    assert resp.status_code == 201, resp.text
    ticket_id = resp.json()["id"]
    assert len(fake.requests) == 1
    other = await _api_key_headers(db_session, admin_user.id)  # foreign ticket: 404, even for admins
    assert (await client.get(f"{BASE}/tickets/{ticket_id}", headers=other)).status_code == 404


@pytest.mark.asyncio
async def test_scoped_api_key_refused_by_support_user(db_session, viewer_user):
    from fastapi import HTTPException
    from starlette.requests import Request

    from app.api.v1.support import support_user
    from app.core.security import Principal

    request = Request({"type": "http", "headers": [], "state": {}})
    request.state.principal = Principal(auth_type="api_key", user_id=viewer_user.id, scopes=["spools:read"])
    with pytest.raises(HTTPException) as exc:
        await support_user(request, db_session)
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_device_principal_refused_by_support_user(db_session):
    from fastapi import HTTPException
    from starlette.requests import Request

    from app.api.v1.support import support_user
    from app.core.security import Principal

    request = Request({"type": "http", "headers": [], "state": {}})
    request.state.principal = Principal(auth_type="device", device_id=1)
    with pytest.raises(HTTPException) as exc:
        await support_user(request, db_session)
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_attachment_proxy_checks_type_and_sets_headers(auth_client, fake, monkeypatch):
    client, csrf = auth_client
    ticket = (await _create(client, csrf, files=[_png()])).json()
    att = (await client.get(f"{BASE}/tickets/{ticket['id']}")).json()["attachments"][0]
    resp = await client.get(att["url"])
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert "no-store" in resp.headers["cache-control"] and "private" in resp.headers["cache-control"]
    orig = fake.handler

    def html(request):
        if "/attachments/" in request.url.path:
            return httpx.Response(200, content=b"<script>", headers={"content-type": "text/html"})
        return orig(request)

    monkeypatch.setattr(client_mod, "_TRANSPORT", httpx.MockTransport(html))
    assert (await client.get(att["url"])).status_code == 502


@pytest.mark.asyncio
async def test_screenshot_limits(auth_client, fake):
    client, csrf = auth_client
    assert (await _create(client, csrf, files=[_png()] * 4)).json()["detail"]["code"] == "too_many_screenshots"
    big = b"\x89PNG\r\n\x1a\n" + b"0" * (2 * 1024 * 1024 + 1)
    assert (await _create(client, csrf, files=[big])).json()["detail"]["code"] == "screenshot_too_large"
    assert (await _create(client, csrf, files=[b"GIF89a....."])).json()["detail"]["code"] == "screenshot_invalid"
    assert fake.requests == []


# ─── replies, close, delete ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reply_draft_retry_close_delete(auth_client, fake, db_session):
    client, csrf = auth_client
    ticket = (await _create(client, csrf)).json()
    data = {"payload": json.dumps({"body": "Noch eine Info", "attach_log": True, "logs_confirmed": True})}
    fake.fail_with = httpx.Response(503, json={"detail": "down"})
    detail = (await client.post(f"{BASE}/tickets/{ticket['id']}/messages", data=data, headers=_h(csrf))).json()
    msg = detail["messages"][0]
    assert msg["state"] == "draft" and msg["send_error"]
    fake.fail_with = None
    detail = (await client.post(f"{BASE}/tickets/{ticket['id']}/resend", headers=_h(csrf))).json()
    assert detail["messages"][0]["state"] == "sent"
    refs = [p["client_ref"] for p in fake.payloads(suffix="/messages")]
    assert len(refs) == 2 and refs[0] == refs[1]
    assert fake.payloads(suffix="/messages")[1]["log"]
    assert (await client.post(f"{BASE}/tickets/{ticket['id']}/close", headers=_h(csrf))).json()["status"] == "done"
    assert (await client.delete(f"{BASE}/tickets/{ticket['id']}", headers=_h(csrf))).status_code == 204
    assert fake.deleted == [101]
    assert await db_session.scalar(select(SupportTicket)) is None


@pytest.mark.asyncio
async def test_create_feedback_ticket(auth_client, fake):
    client, csrf = auth_client
    resp = await _create(client, csrf, {"type": "feedback", "steps": None, "logs_confirmed": False, "browser_errors": []})
    assert resp.status_code in (200, 201)
    assert resp.json()["type"] == "feedback"
    assert not fake.payloads()[0].get("log")


@pytest.mark.asyncio
async def test_reply_log_only_for_bugs_and_draft_discard(auth_client, fake):
    client, csrf = auth_client
    ticket = (await _create(client, csrf, {"type": "feature", "steps": None})).json()
    data = {"payload": json.dumps({"body": "mehr Text", "attach_log": True, "logs_confirmed": True})}
    resp = await client.post(f"{BASE}/tickets/{ticket['id']}/messages", data=data, headers=_h(csrf))
    assert resp.json()["detail"]["code"] == "log_not_allowed"
    fake.fail_with = httpx.ConnectError("x")
    plain = {"payload": json.dumps({"body": "mehr Text"})}
    detail = (await client.post(f"{BASE}/tickets/{ticket['id']}/messages", data=plain, headers=_h(csrf))).json()
    mid = detail["messages"][0]["id"]
    assert (await client.delete(f"{BASE}/tickets/{ticket['id']}/messages/{mid}", headers=_h(csrf))).status_code == 204
    assert (await client.get(f"{BASE}/tickets/{ticket['id']}")).json()["messages"] == []


@pytest.mark.asyncio
async def test_draft_ticket_can_be_discarded_without_request(auth_client, fake):
    client, csrf = auth_client
    fake.fail_with = httpx.ConnectError("x")
    draft = (await _create(client, csrf, files=[_png()])).json()
    n = len(fake.requests)
    assert (await client.delete(f"{BASE}/tickets/{draft['id']}", headers=_h(csrf))).status_code == 204
    assert len(fake.requests) == n
    assert list(svc.attachments_dir().glob("*")) == []


# ─── key and instance ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_key_format_stable_and_encrypted(db_session):
    first = await svc.get_credentials(db_session)
    second = await svc.get_credentials(db_session)
    assert KEY_RE.match(first.key) and first == second
    base64.urlsafe_b64decode(first.key + "=")
    stored = await db_session.scalar(select(AppSettings.support_key_enc))
    assert first.key not in stored
    assert first.key not in repr(first)


@pytest.mark.asyncio
async def test_key_race_loser_uses_the_stored_key(db_session):
    await fdb_http.load_instance_id(db_session)
    winner = app_secret.encrypt_app_secret(svc.new_support_key())
    loser = app_secret.encrypt_app_secret(svc.new_support_key())
    assert await svc.ensure_key_enc(db_session, winner) == winner
    # another worker came second: its key is discarded, the stored one is used
    assert await svc.ensure_key_enc(db_session, loser) == winner
    creds = await svc.get_credentials(db_session)
    assert creds.key == app_secret.decrypt_app_secret(winner)


@pytest.mark.asyncio
async def test_reset_connection_admin_only_and_disconnects_old_tickets(auth_client, fake, db_session, normal_user):
    client, csrf = auth_client
    ticket = (await _create(client, csrf)).json()
    old_id = await db_session.scalar(select(AppSettings.instance_id))
    old_key = (await svc.get_credentials(db_session)).key
    client2, csrf2 = await _create_session(client, db_session, normal_user.id)
    assert (await client2.post(f"{BASE}/reset-connection", headers=_h(csrf2))).status_code == 403
    client, csrf = await _create_session(client, db_session, (await db_session.scalar(select(SupportTicket))).user_id)
    assert (await client.post(f"{BASE}/reset-connection", headers=_h(csrf))).status_code == 204
    db_session.expire_all()
    assert await db_session.scalar(select(AppSettings.instance_id)) != old_id
    assert (await svc.get_credentials(db_session)).key != old_key
    detail = (await client.get(f"{BASE}/tickets/{ticket['id']}")).json()
    assert detail["connected"] is False
    n = len(fake.requests)
    resp = await client.post(f"{BASE}/tickets/{ticket['id']}/close", headers=_h(csrf))
    assert resp.status_code == 409 and resp.json()["detail"]["code"] == "support_ticket_disconnected"
    assert len(fake.requests) == n
    assert (await client.delete(f"{BASE}/tickets/{ticket['id']}", headers=_h(csrf))).status_code == 204
    assert len(fake.requests) == n  # disconnected: local delete only


@pytest.mark.asyncio
async def test_log_preview_admin_only(client, db_session, admin_user, viewer_user):  # noqa: F811
    c, csrf = await _create_session(client, db_session, admin_user.id)
    resp = await c.post(f"{BASE}/log-preview", json={"browser_errors": []}, headers=_h(csrf))
    assert resp.status_code == 200 and "size" in resp.json()
    c, csrf = await _create_session(client, db_session, viewer_user.id)
    assert (await c.post(f"{BASE}/log-preview", json={}, headers=_h(csrf))).status_code == 403


@pytest.mark.asyncio
async def test_status_never_contains_key_or_instance(auth_client, fake, db_session):
    client, csrf = auth_client
    await _create(client, csrf)
    creds = await svc.get_credentials(db_session)
    texts = [
        (await client.get(f"{BASE}/status")).text,
        (await client.get(f"{BASE}/tickets")).text,
        (await client.get(f"{BASE}/tickets/1")).text,
    ]
    for text in texts:
        assert creds.key not in text and creds.instance_id not in text


# ─── sync ─────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_sync_without_tickets_makes_no_request(auth_client, fake, db_session):
    client, csrf = auth_client
    resp = await client.post(f"{BASE}/sync", headers=_h(csrf))
    assert resp.status_code == 200 and resp.json()["synced"] is False
    await svc.run_sync_once()
    assert fake.requests == []


@pytest.mark.asyncio
async def test_sync_updates_messages_unread_and_deleted_and_cooldown(auth_client, fake, db_session):
    client, csrf = auth_client
    ticket = (await _create(client, csrf)).json()
    other = (await _create(client, csrf, {"title": "Zweites Ticket hier"})).json()
    remote = fake.tickets[101]
    remote["status"] = "waiting_for_user"
    remote["fixed_in_version"] = "2.20.1"
    remote["messages"].append(
        {"id": 5, "client_ref": None, "author": "support", "body": "<b>Bitte testen</b>",
         "created_at": datetime.now(UTC).isoformat(), "attachments": []}
    )
    fake.deleted_ids = [102]
    resp = await client.post(f"{BASE}/sync", headers=_h(csrf))
    assert resp.status_code == 200 and resp.json()["synced"] is True
    get = [r for r in fake.requests if r.method == "GET" and r.url.path.endswith("/tickets")]
    assert len(get) == 1
    db_session.expire_all()
    detail = (await client.get(f"{BASE}/tickets/{ticket['id']}")).json()
    assert detail["status"] == "waiting_for_user" and detail["fixed_in_version"] == "2.20.1"
    assert detail["unread"] is True and detail["messages"][0]["body"] == "<b>Bitte testen</b>"  # raw, frontend escapes
    assert (await client.get(f"{BASE}/status")).json()["unread_count"] == 1
    assert (await client.get(f"{BASE}/tickets/{other['id']}")).status_code == 404  # deleted remotely
    await client.post(f"{BASE}/tickets/{ticket['id']}/read", headers=_h(csrf))
    assert (await client.get(f"{BASE}/status")).json()["unread_count"] == 0
    # 60 s lock, no request
    n = len(fake.requests)
    again = await client.post(f"{BASE}/sync", headers=_h(csrf))
    assert again.status_code == 429 and again.json()["detail"]["code"] == "support_sync_cooldown"
    assert again.json()["detail"]["retry_after"] > 0
    assert len(fake.requests) == n
    # after the lock, since is sent
    await db_session.execute(update(SupportState).values(last_sync_attempt_at=datetime.now(UTC) - timedelta(seconds=61)))
    await db_session.commit()
    await client.post(f"{BASE}/sync", headers=_h(csrf))
    assert "since" in dict(fake.requests[-1].url.params)


@pytest.mark.asyncio
async def test_sync_ai_generated_only_true_on_support_messages(auth_client, fake, db_session):
    client, csrf = auth_client
    ticket = (await _create(client, csrf)).json()
    long_body = "x" * 6000 + "\n" + "label-end " * 49 + "END"  # 6000 + label of 500 characters
    now = datetime.now(UTC).isoformat()
    cases = [
        (5, "support", True, True),
        (6, "support", None, False),  # field missing (older server)
        (7, "support", "true", False),
        (8, "support", 1, False),
        (9, "sender", True, False),
    ]
    remote = fake.tickets[101]
    for mid, author, value, _expected in cases:
        item = {"id": mid, "client_ref": None, "author": author, "body": f"m{mid}", "created_at": now, "attachments": []}
        if mid != 6:
            item["ai_generated"] = value
        remote["messages"].append(item)
    remote["messages"].append(
        {"id": 10, "client_ref": None, "author": "support", "body": long_body, "ai_generated": True,
         "created_at": now, "attachments": []}
    )
    assert (await client.post(f"{BASE}/sync", headers=_h(csrf))).status_code == 200
    db_session.expire_all()
    messages = (await client.get(f"{BASE}/tickets/{ticket['id']}")).json()["messages"]
    by_body = {m["body"]: m for m in messages}
    for mid, _author, _value, expected in cases:
        assert by_body[f"m{mid}"]["ai_generated"] is expected, mid
    assert by_body[long_body]["ai_generated"] is True and by_body[long_body]["body"].endswith("END")
    # kept up to date on the next sync
    for item in remote["messages"]:
        if item["id"] == 5:
            item["ai_generated"] = False
    await db_session.execute(update(SupportState).values(last_sync_attempt_at=datetime.now(UTC) - timedelta(seconds=61)))
    await db_session.commit()
    assert (await client.post(f"{BASE}/sync", headers=_h(csrf))).status_code == 200
    db_session.expire_all()
    messages = (await client.get(f"{BASE}/tickets/{ticket['id']}")).json()["messages"]
    assert {m["body"]: m["ai_generated"] for m in messages}["m5"] is False


@pytest.mark.asyncio
async def test_migration_adds_and_drops_ai_generated():
    from pathlib import Path

    import sqlalchemy as sa
    from alembic.config import Config
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(Path(__file__).parents[1] / "alembic.ini")))
    revision = script.get_revision("d7a3f9b1c640")
    assert revision.down_revision == "c5e8a1d3f927"
    assert script.get_revision("d7a3f9b1c640") is not None  # the head is pinned in test_migration_graph.py
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE support_messages (id INTEGER PRIMARY KEY, body TEXT)")
        conn.exec_driver_sql("INSERT INTO support_messages (id, body) VALUES (1, 'old')")
        with Operations.context(MigrationContext.configure(conn)):
            revision.module.upgrade()
            revision.module.upgrade()  # idempotent
            assert "ai_generated" in {c["name"] for c in sa.inspect(conn).get_columns("support_messages")}
            assert conn.exec_driver_sql("SELECT ai_generated FROM support_messages").scalar() in (0, False)
            revision.module.downgrade()
            assert "ai_generated" not in {c["name"] for c in sa.inspect(conn).get_columns("support_messages")}


@pytest.mark.asyncio
async def test_loop_only_for_open_tickets(auth_client, fake, db_session):
    client, csrf = auth_client
    ticket = (await _create(client, csrf)).json()
    await client.post(f"{BASE}/tickets/{ticket['id']}/close", headers=_h(csrf))
    assert await svc.has_open_tickets() is False
    n = len(fake.requests)
    await svc.run_sync_once()
    assert len(fake.requests) == n
    assert svc.instance_offset_seconds("ab" * 16) < 1800


# ─── backup / restore ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_export_has_no_key_and_restore_keeps_key_and_drops_local_tickets(
    auth_client, fake, db_session, tmp_path, monkeypatch
):
    from app.api.v1 import system

    monkeypatch.setattr(system, "_get_backup_dir", lambda: tmp_path)
    client, csrf = auth_client
    await _create(client, csrf, files=[_png()])
    creds = await svc.get_credentials(db_session)
    exported = await client.get("/api/v1/admin/system/backup/export?format=jsonl")
    assert exported.status_code == 200
    text = exported.content.decode()
    assert creds.key not in text and "support_key_enc" not in text
    assert "support_tickets" not in text and "Drucker bricht ab" not in text
    # a foreign key inside a backup must not replace ours
    foreign = app_secret.encrypt_app_secret(svc.new_support_key())
    assert creds.instance_id in text
    tampered = text.replace('"instance_id"', f'"support_key_enc": "{foreign}", "instance_id"', 1)
    # ... nor may a backup of another installation bring its ID along
    tampered = tampered.replace(creds.instance_id, "ab" * 16)
    resp = await client.post(
        "/api/v1/admin/system/backup/import",
        files={"file": ("backup.jsonl", tampered.encode(), exported.headers["content-type"])},
        headers=_h(csrf),
    )
    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    after = await svc.get_credentials(db_session)
    assert after.key == creds.key and after.instance_id == creds.instance_id
    assert await db_session.scalar(select(SupportTicket)) is None
    assert await db_session.scalar(select(SupportSender)) is None
    assert list(svc.attachments_dir().glob("*")) == []


@pytest.mark.asyncio
async def test_migration_creates_and_drops_support_tables(tmp_path):
    from pathlib import Path

    import sqlalchemy as sa
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    module = ScriptDirectory.from_config(config).get_revision("a7c2e9f4b615").module
    engine = sa.create_engine("sqlite://")
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE users (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql("CREATE TABLE app_settings (id INTEGER PRIMARY KEY)")
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            module.upgrade()
            module.upgrade()  # idempotent
            names = set(sa.inspect(conn).get_table_names())
            assert {"support_tickets", "support_messages", "support_attachments", "support_senders", "support_state"} <= names
            assert "support_key_enc" in {c["name"] for c in sa.inspect(conn).get_columns("app_settings")}
            module.downgrade()
            names = set(sa.inspect(conn).get_table_names())
            assert not any(n.startswith("support_") for n in names)
            assert "support_key_enc" not in {c["name"] for c in sa.inspect(conn).get_columns("app_settings")}


@pytest.mark.asyncio
async def test_every_logged_in_user_may_send_even_a_viewer(viewer_auth_client, fake):  # noqa: F811
    client, csrf = viewer_auth_client
    resp = await _create(client, csrf)
    assert resp.status_code == 201
    status = (await client.get(f"{BASE}/status")).json()
    assert status["is_admin"] is False and status["display_name"] == "Test Viewer"


@pytest.mark.asyncio
async def test_real_log_collection_is_what_gets_sent(auth_client, fake, monkeypatch):
    from app.services import support_log_service

    monkeypatch.setattr(svc, "collect_support_log", support_log_service.collect_support_log)
    client, csrf = auth_client
    resp = await _create(client, csrf, {"browser_errors": [{"kind": "error", "message": "token=abc123secret mail a@b.de"}]})
    assert resp.json()["status"] == "new"
    log = fake.payloads()[0]["log"]
    assert "===== Umgebung =====" in log and "===== Browserfehler =====" in log
    assert "abc123secret" not in log and "a@b.de" not in log


async def test_no_open_transaction_while_waiting_for_the_filaman_db(auth_client, fake, db_session, monkeypatch):
    """An open write transaction during the request would lock SQLite for all users."""
    client, csrf = auth_client
    seen = []
    original = svc.remote_request
    original_send = svc.send_ticket

    async def send(db, user_id, ticket):
        async def spy(*args, **kwargs):
            seen.append(db.in_transaction())
            return await original(*args, **kwargs)

        monkeypatch.setattr(svc, "remote_request", spy)
        return await original_send(db, user_id, ticket)

    monkeypatch.setattr(svc, "send_ticket", send)
    assert (await _create(client, csrf)).status_code == 201
    assert seen == [False]


async def test_pillow_limit_is_not_changed_globally():
    from PIL import Image

    before = Image.MAX_IMAGE_PIXELS
    await svc.inspect_images([_png()])
    assert Image.MAX_IMAGE_PIXELS == before


async def test_drafts_can_be_discarded_with_a_broken_key(auth_client, fake, db_session, monkeypatch):
    client, csrf = auth_client

    async def broken(*args, **kwargs):
        raise svc.FilamentDBError(502, "support_unreachable", "down")

    monkeypatch.setattr(svc, "remote_request", broken)
    ticket_id = (await _create(client, csrf)).json()["id"]

    async def no_key(db):
        raise svc.error(409, "support_key_undecryptable", "broken")

    monkeypatch.setattr(svc, "get_credentials", no_key)
    resp = await client.delete(f"/api/v1/support/tickets/{ticket_id}", headers=_h(csrf))
    assert resp.status_code == 204


@pytest.mark.parametrize("path", ["tickets", "tickets/1/messages"])
@pytest.mark.parametrize("chunked", [False, True])
async def test_body_is_limited_before_parsing_even_without_login(client, path, chunked):
    part = b"x" * (1024 * 1024)

    async def body():
        for _ in range(11):
            yield part

    resp = await client.post(
        f"{BASE}/{path}",
        content=body() if chunked else part * 11,
        headers={"content-type": "multipart/form-data; boundary=b"},
    )
    assert resp.status_code == 413
