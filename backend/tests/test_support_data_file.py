"""Support tickets: JSON data file (docs/support-messages.md, "JSON-Dateien")."""

import json
import re

import httpx
import pytest
from sqlalchemy import select

from app.core.log_redaction import Redactor
from app.models import SupportAttachment
from app.services import support_datafile as df
from app.services import support_service as svc
from tests.test_support_tickets import BASE, _create, _h, _isolated, fake  # noqa: F401


def _sent_data_file(request: httpx.Request) -> tuple[str, str, bytes] | None:
    body = request.content
    match = re.search(
        rb'name="data_file"; filename="([^"]*)"\r\ncontent-type: ([^\r]*)\r\n\r\n(.*?)\r\n--', body, re.S | re.I
    )
    return (match.group(1).decode(), match.group(2).decode(), match.group(3)) if match else None


def _post(client, csrf, files, payload=None, path="tickets"):
    return client.post(
        f"{BASE}/{path}",
        data={"payload": json.dumps(payload or {})},
        files=files,
        headers=_h(csrf),
    )


def _upload(content: bytes | str, name="filaman-mqtt-printer-3-20261208-101500.json"):
    if isinstance(content, str):
        content = content.encode()
    return [("data_file", (name, content, "application/json"))]


async def _create_with(client, csrf, content, name="dbg.json", payload=None):
    body = {
        "type": "feedback",
        "title": "H3C Daten",
        "body": "Hier sind die vollständigen MQTT-Daten meines Druckers.",
        "sender_name": "Max",
        "language": "de",
    }
    body.update(payload or {})
    return await client.post(
        f"{BASE}/tickets", data={"payload": json.dumps(body)}, files=_upload(content, name), headers=_h(csrf)
    )


# ─── redaction ────────────────────────────────────────────────────────────


def _mask(value):
    return df.redact_json(value, Redactor())


def test_secret_keys_are_masked_by_word():
    out = _mask(
        {
            "sn": "01P00A123456789",
            "serial": "x",
            "dev_id": "y",
            "accessCode": "12345678",
            "lan_access_code": "1",
            "ip": "10.0.0.2",
            "mac": "AA",
            "host": "h",
            "user": "u",
            "email": "e",
            "token": "t",
            "password": "p",
            "nested": [{"printerSerial": "z", "ok": 1}],
        }
    )
    assert all(out[k] == "***" for k in ("sn", "serial", "dev_id", "accessCode", "lan_access_code", "ip", "mac", "host", "user", "email", "token", "password"))
    assert out["nested"] == [{"printerSerial": "***", "ok": 1}]


def test_lookalike_keys_and_version_strings_stay():
    out = _mask({"snow": 8192, "tray_now": "0", "info": "240002006", "ship": 1, "tip": 2, "ver": "01.01.03.00"})
    assert out == {"snow": 8192, "tray_now": "0", "info": "240002006", "ship": 1, "tip": 2, "ver": "01.01.03.00"}


def test_strings_are_masked_topic_ip_serial():
    out = _mask(
        {
            "topic": "device/01P00A123456789/report",
            "t2": "device/ANYTHING/request",
            "msg": "printer at 192.168.1.50 serial 01P00A123456789",
        }
    )
    assert out["topic"] == "device/***/report"
    assert out["t2"] == "device/***/request"
    assert "192.168.1.50" not in out["msg"] and "01P00A123456789" not in out["msg"]


def test_known_serials_of_the_database_are_masked():
    redactor = Redactor(serials=["SOMEPRINTER42"])
    assert "SOMEPRINTER42" not in json.dumps(df.redact_json({"note": "printer SOMEPRINTER42 ok"}, redactor))


def test_filename_is_sanitized():
    assert df.sanitize_filename("../a b/c d?.JSON") == "c_d.json"
    assert df.sanitize_filename("") == "data.json"
    assert df.sanitize_filename("ä.txt") == "txt.json" or df.sanitize_filename("ä.txt").endswith(".json")


# ─── upload validation ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_data_file_too_large_is_413(auth_client, fake):
    client, csrf = auth_client
    big = b'{"a":"' + b"x" * (2 * 1024 * 1024) + b'"}'
    resp = await _create_with(client, csrf, big)
    assert resp.status_code == 413 and resp.json()["detail"]["code"] == "data_file_too_large"
    assert fake.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [b"not json", b"\xff\xfe\x00", b"42", b'"text"', b""])
async def test_data_file_invalid_is_422(auth_client, fake, content):
    client, csrf = auth_client
    resp = await _create_with(client, csrf, content)
    assert resp.status_code == 422 and resp.json()["detail"]["code"] == "data_file_invalid"
    assert fake.requests == []


@pytest.mark.asyncio
async def test_two_data_files_are_422(auth_client, fake):
    client, csrf = auth_client
    files = _upload("{}") + _upload("[]")
    resp = await _post(
        client,
        csrf,
        files,
        {"type": "feedback", "title": "Zwei Dateien", "body": "Das sind zwei Dateien auf einmal.", "sender_name": "Max"},
    )
    assert resp.status_code == 422 and resp.json()["detail"]["code"] == "too_many_data_files"
    assert fake.requests == []


# ─── sending ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_sends_masked_compact_data_file(auth_client, fake, db_session):
    client, csrf = auth_client
    source = {"entries": [{"topic": "device/01P00A123456789/report", "payload": {"sn": "01P00A123456789", "snow": 1, "ip": "10.1.2.3"}}]}
    resp = await _create_with(client, csrf, json.dumps(source, indent=2), name="../my debug.json")
    assert resp.status_code == 201, resp.text
    name, ctype, body = _sent_data_file(fake.requests[0])
    assert name == "my_debug.json" and ctype == "application/json"
    text = body.decode()
    assert " " not in text.replace("device/***/report", "")  # compact
    sent = json.loads(text)
    assert sent["entries"][0]["topic"] == "device/***/report"
    assert sent["entries"][0]["payload"] == {"sn": "***", "snow": 1, "ip": "***"}
    assert "01P00A123456789" not in text and "10.1.2.3" not in text
    detail = resp.json()
    atts = [a for a in detail["attachments"] if a["kind"] == "data_file"]
    assert atts and atts[0]["filename"] == "dbg.json" and atts[0]["size_bytes"] == 5
    # download through the proxy: json + attachment, own ticket only
    dl = await client.get(atts[0]["url"])
    assert dl.status_code == 200
    assert dl.headers["content-type"].startswith("application/json")
    assert dl.headers["content-disposition"].startswith("attachment;")
    assert dl.headers["x-content-type-options"] == "nosniff"


@pytest.mark.asyncio
async def test_draft_keeps_data_file_and_resends_it(auth_client, fake, db_session):
    client, csrf = auth_client
    fake.fail_with = httpx.ConnectError("down")
    resp = await _create_with(client, csrf, '{"sn":"SECRET123","a":1}')
    draft = resp.json()
    assert draft["is_draft"]
    files = list(svc.attachments_dir().glob("*.json"))
    assert len(files) == 1
    assert json.loads(files[0].read_text()) == {"sn": "***", "a": 1}
    atts = draft["attachments"]
    assert atts[0]["kind"] == "data_file" and atts[0]["filename"].endswith(".json")
    # draft download works offline
    assert (await client.get(atts[0]["url"])).json() == {"sn": "***", "a": 1}

    fake.fail_with = None
    done = (await client.post(f"{BASE}/tickets/{draft['id']}/resend", headers=_h(csrf))).json()
    assert not done["is_draft"]
    sent = _sent_data_file(fake.requests[-1])
    assert sent and json.loads(sent[2]) == {"sn": "***", "a": 1}
    assert list(svc.attachments_dir().glob("*")) == []


@pytest.mark.asyncio
async def test_discarding_a_draft_deletes_the_data_file(auth_client, fake, db_session):
    client, csrf = auth_client
    fake.fail_with = httpx.ConnectError("down")
    draft = (await _create_with(client, csrf, "{}")).json()
    assert len(list(svc.attachments_dir().glob("*.json"))) == 1
    assert (await client.delete(f"{BASE}/tickets/{draft['id']}", headers=_h(csrf))).status_code == 204
    assert list(svc.attachments_dir().glob("*")) == []


@pytest.mark.asyncio
async def test_reply_with_data_file_and_data_files_shape(auth_client, fake, db_session):
    client, csrf = auth_client
    ticket = (await _create_with(client, csrf, "{}")).json()
    reply = await client.post(
        f"{BASE}/tickets/{ticket['id']}/messages",
        data={"payload": json.dumps({"body": "Hier noch mehr Daten"})},
        files=_upload('{"password":"x","v":2}'),
        headers=_h(csrf),
    )
    assert reply.status_code == 201, reply.text
    sent = _sent_data_file(fake.requests[-2] if fake.requests[-1].method == "GET" else fake.requests[-1])
    assert sent and json.loads(sent[2]) == {"password": "***", "v": 2}
    message = reply.json()["messages"][-1]
    assert message["attachments"][0]["kind"] == "data_file"
    assert message["attachments"][0]["filename"] == "dbg.json"

    # Alternative DB shape: separate data_files array
    remote = next(iter(fake.tickets.values()))
    remote["messages"].append(
        {
            "id": 50,
            "client_ref": "r-50",
            "author": "sender",
            "body": "zweite",
            "created_at": "2026-12-08T10:00:00+00:00",
            "attachments": [],
            "data_files": [{"id": 77, "filename": "other.json", "size_bytes": 1234}],
        }
    )
    await client.post(f"{BASE}/sync", headers=_h(csrf))
    detail = (await client.get(f"{BASE}/tickets/{ticket['id']}")).json()
    last = next(m for m in detail["messages"] if m["body"] == "zweite")
    assert last["attachments"][0]["kind"] == "data_file"
    assert last["attachments"][0]["filename"] == "other.json"
    assert last["attachments"][0]["size_bytes"] == 1234
    rows = (await db_session.execute(select(SupportAttachment).where(SupportAttachment.remote_id == 77))).scalars().all()
    assert len(rows) == 1 and rows[0].content_type == "application/json"


@pytest.mark.asyncio
async def test_attachments_shape_with_kind_data_file_is_read_too(auth_client, fake, db_session):
    client, csrf = auth_client
    ticket = (await _create_with(client, csrf, "{}")).json()
    remote = next(iter(fake.tickets.values()))
    remote["data_files"] = []
    remote["attachments"] = [{"id": 8, "kind": "data_file", "filename": "alt.json", "size_bytes": 99}]
    await client.post(f"{BASE}/sync", headers=_h(csrf))
    detail = (await client.get(f"{BASE}/tickets/{ticket['id']}")).json()
    assert [(a["kind"], a["filename"], a["size_bytes"]) for a in detail["attachments"]] == [("data_file", "alt.json", 99)]


def test_refuses_nesting_deeper_than_the_db_allows():
    ok = json.dumps(_nested(32)).encode()
    df.build_data_file(ok, "a.json", Redactor())
    with pytest.raises(ValueError, match="data_file_invalid"):
        df.build_data_file(json.dumps(_nested(33)).encode(), "a.json", Redactor())


def test_refuses_too_many_values(monkeypatch):
    monkeypatch.setattr(df, "MAX_VALUES", 10)
    with pytest.raises(ValueError, match="data_file_invalid"):
        df.build_data_file(json.dumps(list(range(20))).encode(), "a.json", Redactor())


def _nested(depth: int):
    value: object = 1
    for _ in range(depth):
        value = [value]
    return value
