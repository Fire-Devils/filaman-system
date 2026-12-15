import json

import httpx
import pytest

from app.services import firmware_changelog as fc

from tests.test_rbac import viewer_auth_client, viewer_user  # noqa: F401

URL = "/api/v1/admin/firmware/changelog"


def entry(version, text="Fixed", date="2026-11-27", lang="de"):
    return {"version": version, "date": date, "changes": {lang: [{"type": "fix", "text": text}]}}


def release(tag, body="Notes", **extra):
    return {"tag_name": tag, "published_at": "2026-11-01T10:00:00Z", "body": body, "draft": False, "prerelease": False, **extra}


class Net:
    """Fake network: values are JSON data, an int (status), or an Exception."""

    def __init__(self, monkeypatch, changelog, releases):
        self.changelog = changelog
        self.releases = releases
        self.hits: list[str] = []
        factory = httpx.AsyncClient
        monkeypatch.setattr(fc.httpx, "AsyncClient", lambda **kw: factory(transport=httpx.MockTransport(self.respond), **kw))

    def respond(self, request):
        url = str(request.url)
        self.hits.append(url)
        value = self.changelog if url == fc.CHANGELOG_URL else self.releases
        if isinstance(value, Exception):
            raise value
        if isinstance(value, int):
            return httpx.Response(value)
        if isinstance(value, bytes):
            return httpx.Response(200, content=value)
        return httpx.Response(200, json=value)


@pytest.fixture(autouse=True)
def tmp_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(fc, "DATA_DIR", tmp_path)
    return tmp_path / "firmware_changelog.json"


@pytest.fixture
def clock(monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(fc.time, "time", lambda: now[0])
    return now


@pytest.mark.asyncio
async def test_merge_prefers_changelog_and_falls_back_to_releases(monkeypatch):
    Net(
        monkeypatch,
        {"versions": [entry("4.2.2"), entry("4.2.0", lang="en")]},
        [release("v4.2.2", "dup"), release("v4.1.0", "Release body"), release("v3.9.0"), release("v4.3.0", draft=True), release("v4.4.0", prerelease=True), release("junk")],
    )
    versions, stale = await fc.get_changelog()
    assert stale is False
    assert [v["version"] for v in versions] == ["4.2.2", "4.2.0", "4.1.0"]
    assert versions[0]["body"] is None and versions[0]["changes"]["de"][0]["text"] == "Fixed"
    assert versions[2]["body"] == "Release body" and versions[2]["changes"] == {}


@pytest.mark.asyncio
async def test_unreleased_and_malformed_entries_dropped(monkeypatch):
    Net(
        monkeypatch,
        {
            "extra": 1,
            "versions": [
                entry("UNRELEASED"),
                "nope",
                {"version": "4.0.1"},
                {"version": "4.0.2", "changes": {"de": [{"type": "fix"}, {"type": "fix", "text": "ok", "x": 1}, 5]}},
                {"version": "bad version", "changes": {"de": [{"type": "fix", "text": "x"}]}},
                entry("4.0.3", text="x" * (fc.MAX_TEXT + 100)),
            ],
        },
        [],
    )
    versions, _ = await fc.get_changelog()
    assert [v["version"] for v in versions] == ["4.0.3", "4.0.2"]
    assert len(versions[0]["changes"]["de"][0]["text"]) == fc.MAX_TEXT
    assert versions[1]["changes"]["de"] == [{"type": "fix", "text": "ok"}]


@pytest.mark.asyncio
async def test_release_body_capped(monkeypatch):
    Net(monkeypatch, {"versions": []}, [release("4.1.0", "y" * 20000)])
    versions, _ = await fc.get_changelog()
    assert len(versions[0]["body"]) == fc.MAX_BODY


@pytest.mark.asyncio
async def test_offline_without_cache(monkeypatch, tmp_cache):
    Net(monkeypatch, httpx.ConnectError("down"), 500)
    assert await fc.get_changelog() == ([], True)


@pytest.mark.asyncio
async def test_offline_with_cache_keeps_versions_independently(monkeypatch, clock):
    net = Net(monkeypatch, {"versions": [entry("4.2.2")]}, [release("4.1.0")])
    await fc.get_changelog()
    clock[0] += fc.TTL_SECONDS + 1
    net.changelog = httpx.ConnectError("down")  # only one source fails
    net.releases = [release("4.1.0"), release("4.2.5", "new")]
    versions, stale = await fc.get_changelog()
    assert stale is True
    assert [v["version"] for v in versions] == ["4.2.5", "4.2.2", "4.1.0"]


@pytest.mark.asyncio
async def test_failed_fetch_not_retried_for_ten_minutes(monkeypatch, clock):
    net = Net(monkeypatch, 503, 503)
    await fc.get_changelog()
    assert len(net.hits) == 2
    clock[0] += fc.RETRY_SECONDS - 1
    await fc.get_changelog(["4.2.2"])
    assert len(net.hits) == 2
    clock[0] += 2
    await fc.get_changelog(["4.2.2"])
    assert len(net.hits) == 4


@pytest.mark.asyncio
async def test_ttl_and_missing_version_refresh(monkeypatch, clock):
    net = Net(monkeypatch, {"versions": [entry("4.2.2")]}, [])
    await fc.get_changelog()
    n = len(net.hits)
    clock[0] += 60
    await fc.get_changelog(["4.2.2", "not-a-version"])  # known / invalid -> no refresh
    assert len(net.hits) == n
    await fc.get_changelog(["4.9.9"])  # missing but cache younger than 10 min
    assert len(net.hits) == n
    clock[0] += fc.RETRY_SECONDS
    net.changelog = {"versions": [entry("4.9.9"), entry("4.2.2")]}
    versions, _ = await fc.get_changelog(["4.9.9"])
    assert len(net.hits) == n + 2 and versions[0]["version"] == "4.9.9"
    clock[0] += fc.TTL_SECONDS + 1
    await fc.get_changelog()
    assert len(net.hits) == n + 4


@pytest.mark.asyncio
async def test_corrupt_cache_does_not_crash(monkeypatch, tmp_cache):
    tmp_cache.write_text("{not json", encoding="utf-8")
    Net(monkeypatch, {"versions": [entry("4.2.2")]}, [])
    versions, stale = await fc.get_changelog()
    assert [v["version"] for v in versions] == ["4.2.2"] and stale is False
    assert json.loads(tmp_cache.read_text())["fetched_at"]
    assert not list(tmp_cache.parent.glob("*.tmp"))
    tmp_cache.write_text(json.dumps({"sources": {"changelog": {"entries": "x"}}}), encoding="utf-8")
    assert (await fc.get_changelog())[0]


@pytest.mark.asyncio
async def test_size_cap(monkeypatch):
    big = json.dumps({"versions": [entry("4.2.2", text="z" * 400)] * 1000}).encode()
    assert len(big) > fc.MAX_CHANGELOG_BYTES
    Net(monkeypatch, big, [release("4.1.0")])
    versions, stale = await fc.get_changelog()
    assert stale is True and [v["version"] for v in versions] == ["4.1.0"]


@pytest.mark.asyncio
async def test_redirect_is_not_followed(monkeypatch):
    Net(monkeypatch, 302, 302)
    assert await fc.get_changelog() == ([], True)


@pytest.mark.asyncio
async def test_endpoint_requires_auth(client):
    assert (await client.get(URL)).status_code == 401


@pytest.mark.asyncio
async def test_endpoint_viewer_allowed_and_shape(viewer_auth_client, monkeypatch):  # noqa: F811
    client, _ = viewer_auth_client
    Net(monkeypatch, {"versions": [entry("4.2.2")]}, [])
    r = await client.get(URL, params={"version": "4.2.2"})
    assert r.status_code == 200
    assert r.json() == {"versions": [{"version": "4.2.2", "date": "2026-11-27", "changes": {"de": [{"type": "fix", "text": "Fixed"}]}, "body": None}], "stale": False}
    assert (await client.get(URL, params={"version": "x" * 40})).status_code == 422


@pytest.mark.asyncio
async def test_endpoint_offline_is_not_5xx(auth_client, monkeypatch):
    client, _ = auth_client
    Net(monkeypatch, httpx.ConnectError("down"), httpx.ReadTimeout("slow"))
    r = await client.get(URL)
    assert r.status_code == 200 and r.json() == {"versions": [], "stale": True}
