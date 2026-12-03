from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select

from app.models import AppSettings, InstalledPlugin, NewsRead, User
from app.services import news_service as ns

from tests.test_rbac import _create_session, viewer_user  # noqa: F401

URL = "/api/v1/news"
H = lambda csrf: {"X-CSRF-Token": csrf}  # noqa: E731


def item(news_id, **extra):
    base = {
        "id": news_id,
        "type": "info",
        "title": {"de": f"Titel {news_id}", "en": f"Title {news_id}"},
        "body": {"de": "Text", "en": "Text"},
        "link_url": None,
        "link_label": None,
        "min_version": None,
        "max_version": None,
        "requires_plugin": None,
        "published_at": "2026-12-03T10:00:00Z",
        "expires_at": None,
        "updated_at": "2026-12-03T10:00:00Z",
    }
    base.update(extra)
    return base


class Net:
    def __init__(self, monkeypatch, payload):
        self.payload = payload
        self.hits = []
        self.headers = []
        factory = httpx.AsyncClient
        monkeypatch.setattr(ns.httpx, "AsyncClient", lambda **kw: factory(transport=httpx.MockTransport(self.respond), **kw))

    def respond(self, request):
        self.hits.append(str(request.url))
        self.headers.append(dict(request.headers))
        if isinstance(self.payload, Exception):
            raise self.payload
        if isinstance(self.payload, int):
            return httpx.Response(self.payload)
        return httpx.Response(200, json=self.payload)


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    ns.reset_cache()
    monkeypatch.setattr(ns, "installed_version", lambda: "3.3.0")
    yield
    ns.reset_cache()


@pytest.fixture
def clock(monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(ns.time, "time", lambda: now[0])
    return now


async def get(client):
    r = await client.get(URL)
    assert r.status_code == 200
    return r.json()


@pytest.mark.asyncio
async def test_requires_login(client):
    assert (await client.get(URL)).status_code == 401
    assert (await client.post(f"{URL}/1/read")).status_code == 401
    assert (await client.post(f"{URL}/read-all")).status_code == 401


@pytest.mark.asyncio
async def test_lists_items_without_instance_info(auth_client, monkeypatch):
    client, _ = auth_client
    net = Net(monkeypatch, {"items": [item(1), item(2, type="important")], "generated_at": "x"})
    data = await get(client)
    assert data["enabled"] is True and data["unread_count"] == 2
    assert [i["id"] for i in data["items"]] == [1, 2]
    assert data["items"][0]["read"] is False and "_min" not in data["items"][0]
    assert net.hits == ["https://db.filaman.app/api/v1/news"]
    assert "x-filaman-instance" not in net.headers[0] and net.headers[0]["user-agent"].startswith("FilaMan/")


@pytest.mark.asyncio
async def test_version_filter(auth_client, monkeypatch):
    client, _ = auth_client
    Net(
        monkeypatch,
        {
            "items": [
                item(1, min_version="3.3.0"),
                item(2, min_version="3.4.0"),
                item(3, max_version="3.3.0"),
                item(4, max_version="3.2.9"),
                item(5, min_version="3.0.0", max_version="3.9.9"),
                item(6, min_version="3.10"),  # unreadable: skipped alone
            ]
        },
    )
    assert [i["id"] for i in (await get(client))["items"]] == [1, 3, 5]


@pytest.mark.asyncio
async def test_version_filter_unknown_app_version_hides_constrained(auth_client, monkeypatch):
    client, _ = auth_client
    monkeypatch.setattr(ns, "installed_version", lambda: "unknown")
    Net(monkeypatch, {"items": [item(1), item(2, min_version="1.0.0")]})
    assert [i["id"] for i in (await get(client))["items"]] == [1]


@pytest.mark.asyncio
async def test_plugin_filter(auth_client, db_session, monkeypatch):
    client, _ = auth_client
    db_session.add_all(
        [
            InstalledPlugin(plugin_key="octoprint", name="OctoPrint", version="0.1.0", is_active=True),
            InstalledPlugin(plugin_key="off", name="Off", version="1.0.0", is_active=False),
        ]
    )
    await db_session.commit()
    Net(
        monkeypatch,
        {"items": [item(1, requires_plugin="octoprint"), item(2, requires_plugin="moonraker"), item(3, requires_plugin="off"), item(4)]},
    )
    assert [i["id"] for i in (await get(client))["items"]] == [1, 4]


@pytest.mark.asyncio
async def test_broken_items_skipped_individually(auth_client, monkeypatch):
    client, _ = auth_client
    Net(
        monkeypatch,
        {
            "items": [
                "junk",
                {"id": "x"},
                item(1, title={"de": "nur de"}),
                item(2, link_url="javascript:alert(1)", link_label={"de": "A", "en": "A"}),
                item(3, link_url="//evil.example", link_label={"de": "A", "en": "A"}),
                item(4, link_url="/plugins", link_label={"de": "Plugins", "en": "Plugins"}),
                item(5, type="unknown"),
                item(6, expires_at="2020-01-01T00:00:00Z"),
            ]
        },
    )
    items = {i["id"]: i for i in (await get(client))["items"]}
    assert sorted(items) == [2, 3, 4, 5]
    assert items[2]["link_url"] is None and items[2]["link_label"] is None
    assert items[3]["link_url"] is None
    assert items[4]["link_url"] == "/plugins" and items[4]["link_label"]["de"] == "Plugins"
    assert items[5]["type"] == "info"


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [500, httpx.ConnectError("down"), {"nope": 1}, [1, 2]])
async def test_errors_give_empty_list(auth_client, monkeypatch, payload):
    client, _ = auth_client
    Net(monkeypatch, payload)
    data = await get(client)
    assert data == {"enabled": True, "items": [], "unread_count": 0}


@pytest.mark.asyncio
async def test_cache_and_last_good_result(auth_client, monkeypatch, clock):
    client, _ = auth_client
    net = Net(monkeypatch, {"items": [item(1)]})
    await get(client)
    await get(client)
    assert len(net.hits) == 1
    net.payload = {"items": [item(1), item(2)]}
    clock[0] += 1800
    assert len((await get(client))["items"]) == 1 and len(net.hits) == 1
    clock[0] += 1900  # expired, but the source is down
    net.payload = httpx.ConnectError("down")
    assert [i["id"] for i in (await get(client))["items"]] == [1]
    assert len(net.hits) == 2
    await get(client)  # short retry pause: no new request
    assert len(net.hits) == 2
    clock[0] += 400
    net.payload = {"items": [item(1), item(2)]}
    assert [i["id"] for i in (await get(client))["items"]] == [1, 2]


@pytest.mark.asyncio
async def test_disabled_does_not_fetch(auth_client, db_session, monkeypatch):
    client, csrf = auth_client
    net = Net(monkeypatch, {"items": [item(1)]})
    r = await client.put("/api/v1/admin/app-settings/", json={"news_enabled": False}, headers=H(csrf))
    assert r.status_code == 200 and r.json()["news_enabled"] is False
    assert await get(client) == {"enabled": False, "items": [], "unread_count": 0}
    assert (await client.post(f"{URL}/read-all", headers=H(csrf))).status_code == 204
    assert net.hits == []
    row = (await db_session.execute(select(AppSettings))).scalar_one()
    assert row.news_enabled is False


@pytest.mark.asyncio
async def test_default_enabled_without_settings_row(auth_client, monkeypatch):
    client, _ = auth_client
    Net(monkeypatch, {"items": []})
    assert (await get(client))["enabled"] is True


@pytest.mark.asyncio
async def test_read_state_per_user_and_idempotent(auth_client, db_session, viewer_user, monkeypatch):  # noqa: F811
    client, csrf = auth_client
    Net(monkeypatch, {"items": [item(1), item(2)]})
    assert (await client.post(f"{URL}/1/read", headers=H(csrf))).status_code == 204
    assert (await client.post(f"{URL}/1/read", headers=H(csrf))).status_code == 204
    assert (await client.post(f"{URL}/999/read", headers=H(csrf))).status_code == 204  # unknown id
    data = await get(client)
    assert [i["read"] for i in data["items"]] == [True, False] and data["unread_count"] == 1
    rows = (await db_session.execute(select(NewsRead).where(NewsRead.news_id == 1))).scalars().all()
    assert len(rows) == 1

    client.cookies.clear()
    v_client, _ = await _create_session(client, db_session, viewer_user.id)
    other = await get(v_client)
    assert other["unread_count"] == 2


@pytest.mark.asyncio
async def test_read_all_marks_only_visible(auth_client, db_session, monkeypatch):
    client, csrf = auth_client
    Net(monkeypatch, {"items": [item(1), item(2), item(3, min_version="9.0.0")]})
    assert (await client.post(f"{URL}/read-all", headers=H(csrf))).status_code == 204
    data = await get(client)
    assert data["unread_count"] == 0 and all(i["read"] for i in data["items"])
    ids = {r.news_id for r in (await db_session.execute(select(NewsRead))).scalars().all()}
    assert ids == {1, 2}


@pytest.mark.asyncio
async def test_user_delete_cascades(db_session, admin_user, db_engine):
    from sqlalchemy import event, text

    await db_session.execute(text("PRAGMA foreign_keys = ON"))
    db_session.add(NewsRead(user_id=admin_user.id, news_id=5))
    await db_session.commit()
    await db_session.delete(await db_session.get(User, admin_user.id))
    await db_session.commit()
    assert (await db_session.execute(select(NewsRead))).first() is None
