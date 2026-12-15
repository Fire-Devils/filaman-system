import json

import httpx
import pytest

from app.services import system_changelog as sc

from tests.test_rbac import viewer_auth_client, viewer_user  # noqa: F401

URL = "/api/v1/admin/system/changelog/upstream"


def entry(version, text="Fixed", lang="de"):
    return {"version": version, "date": "2026-12-01", "changes": {lang: [{"type": "fix", "text": text}]}}


class Net:
    def __init__(self, monkeypatch, value):
        self.value = value
        self.hits = 0
        factory = httpx.AsyncClient
        monkeypatch.setattr(sc.httpx, "AsyncClient", lambda **kw: factory(transport=httpx.MockTransport(self.respond), **kw))

    def respond(self, request):
        self.hits += 1
        if isinstance(self.value, Exception):
            raise self.value
        if isinstance(self.value, int):
            return httpx.Response(self.value)
        return httpx.Response(200, json=self.value)


@pytest.fixture(autouse=True)
def tmp_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(sc, "DATA_DIR", tmp_path)
    return tmp_path / "system_changelog.json"


@pytest.fixture
def clock(monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(sc.time, "time", lambda: now[0])
    return now


@pytest.mark.asyncio
async def test_fetch_ok_sorted_and_unreleased_dropped(monkeypatch, tmp_cache):
    Net(monkeypatch, {"versions": [entry("UNRELEASED"), entry("3.9.0"), entry("3.11.0"), entry("3.10.1")]})
    versions, stale = await sc.get_changelog()
    assert stale is False
    assert [v["version"] for v in versions] == ["3.11.0", "3.10.1", "3.9.0"]
    assert json.loads(tmp_cache.read_text())["fetched_at"]
    assert not list(tmp_cache.parent.glob("*.tmp"))


@pytest.mark.asyncio
async def test_large_changelog_with_long_texts_loads(monkeypatch):
    # 3.11.3's changelog.json was 263 KB with entries up to 1458 characters: both used to break.
    long_text = "x" * 1500
    Net(monkeypatch, {"versions": [entry(f"3.{i}.0", long_text) for i in range(200)]})
    versions, stale = await sc.get_changelog()
    assert stale is False and len(versions) == 200
    assert versions[0]["changes"]["de"][0]["text"] == long_text


@pytest.mark.asyncio
async def test_offline_without_cache(monkeypatch):
    Net(monkeypatch, httpx.ConnectError("down"))
    assert await sc.get_changelog() == ([], True)


@pytest.mark.asyncio
async def test_offline_with_cache_is_stale(monkeypatch, clock):
    net = Net(monkeypatch, {"versions": [entry("3.11.0")]})
    await sc.get_changelog()
    clock[0] += sc.TTL_SECONDS + 1
    net.value = httpx.ConnectError("down")
    versions, stale = await sc.get_changelog()
    assert stale is True and [v["version"] for v in versions] == ["3.11.0"]
    hits = net.hits
    clock[0] += 60  # retry pause
    await sc.get_changelog()
    assert net.hits == hits


@pytest.mark.asyncio
async def test_ttl_cache_hit(monkeypatch, clock):
    net = Net(monkeypatch, {"versions": [entry("3.11.0")]})
    await sc.get_changelog()
    clock[0] += 3600
    await sc.get_changelog()
    assert net.hits == 1
    clock[0] += sc.TTL_SECONDS
    await sc.get_changelog()
    assert net.hits == 2


@pytest.mark.asyncio
async def test_endpoint_requires_auth(client):
    assert (await client.get(URL)).status_code == 401


@pytest.mark.asyncio
async def test_endpoint_viewer_allowed(viewer_auth_client, monkeypatch):  # noqa: F811
    client, _ = viewer_auth_client
    Net(monkeypatch, {"versions": [entry("3.11.0")]})
    r = await client.get(URL)
    assert r.status_code == 200
    assert r.json() == {"versions": [{"version": "3.11.0", "date": "2026-12-01", "changes": {"de": [{"type": "fix", "text": "Fixed"}]}, "body": None}], "stale": False}


@pytest.mark.asyncio
async def test_endpoint_offline_is_not_5xx(auth_client, monkeypatch):
    client, _ = auth_client
    Net(monkeypatch, httpx.ReadTimeout("slow"))
    r = await client.get(URL)
    assert r.status_code == 200 and r.json() == {"versions": [], "stale": True}


@pytest.mark.asyncio
async def test_missing_required_version_refetches(monkeypatch, clock):
    net = Net(monkeypatch, {"versions": [entry("3.11.0")]})
    await sc.get_changelog()
    clock[0] += sc.RETRY_SECONDS
    net.value = {"versions": [entry("3.12.0"), entry("3.11.0")]}
    versions, _ = await sc.get_changelog(["3.12.0", "junk"])
    assert net.hits == 2 and versions[0]["version"] == "3.12.0"


@pytest.mark.asyncio
async def test_missing_required_within_retry_pause_no_refetch(monkeypatch, clock):
    net = Net(monkeypatch, {"versions": [entry("3.11.0")]})
    await sc.get_changelog()
    clock[0] += 60
    await sc.get_changelog(["3.12.0"])
    assert net.hits == 1
