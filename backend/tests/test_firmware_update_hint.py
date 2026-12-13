import httpx
import pytest

from app.api.v1 import system as system_api
from app.services import firmware_service

from tests.test_device_firmware import ESP32, S3, make_image
from tests.test_firmware_github_import import asset, mock_github

VC = "/api/v1/admin/system/version-check"
IMPORT = "/api/v1/admin/firmware/github-import"
N_ESP = "upgrade_filaman_firmware_v{}.bin"
N_S3 = "upgrade_filaman_firmware_esp32s3_v{}.bin"


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(firmware_service, "DATA_DIR", tmp_path)
    system_api._invalidate_version_cache()
    yield
    system_api._invalidate_version_cache()


def release(version, s3=True):
    names = [N_ESP.format(version)] + ([N_S3.format(version)] if s3 else [])
    return {"tag_name": f"v{version}", "assets": [asset(n) for n in names] + [asset("filaman_full.bin")]}, names


async def upload(client, csrf, project_image):
    r = await client.post(
        "/api/v1/admin/firmware",
        headers={"X-CSRF-Token": csrf},
        files={"file": ("f.bin", project_image)},
    )
    assert r.status_code in (200, 201), r.text


async def add_device(db_session, **kw):
    from app.models import Device

    db_session.add(Device(name=kw.pop("name", "d"), device_type="scale", token_hash="x", **kw))
    await db_session.commit()


def fw(body):
    return {u["project"]: u for u in body["firmware_updates"]}


@pytest.mark.asyncio
async def test_update_available_and_equal_or_older(auth_client, db_session, monkeypatch):
    client, csrf = auth_client
    await add_device(db_session)
    await upload(client, csrf, make_image(ESP32, "3.5.0"))
    await upload(client, csrf, make_image(S3, "3.6.0"))
    rel, _ = release("3.6.0")
    mock_github(monkeypatch, rel, {})
    body = (await client.get(VC)).json()
    updates = fw(body)
    assert updates[ESP32] == {"project": ESP32, "latest_version": "3.6.0", "current_version": "3.5.0", "update_available": True}
    assert updates[S3]["update_available"] is False  # equal
    system_api._invalidate_version_cache()
    rel.clear()
    rel.update(release("3.5.5")[0])
    updates = fw((await client.get(VC)).json())
    assert updates[S3]["update_available"] is False  # latest older than current
    assert updates[ESP32]["update_available"] is True  # 3.5.5 > 3.5.0


@pytest.mark.asyncio
async def test_no_firmware_in_db(auth_client, db_session, monkeypatch):
    client, _ = auth_client
    await add_device(db_session)
    rel, _ = release("3.6.0", s3=False)
    mock_github(monkeypatch, rel, {})
    updates = fw((await client.get(VC)).json())
    assert list(updates) == [ESP32]
    assert updates[ESP32]["current_version"] is None and updates[ESP32]["update_available"] is True


@pytest.mark.asyncio
async def test_github_down_empty_list(auth_client, monkeypatch):
    client, _ = auth_client
    mock_github(monkeypatch, httpx.ConnectError("boom"), {})
    r = await client.get(VC)
    assert r.status_code == 200
    assert r.json()["firmware_updates"] == []


@pytest.mark.asyncio
async def test_cache_hit_recomputes_current(auth_client, db_session, monkeypatch):
    client, csrf = auth_client
    await add_device(db_session)
    rel, names = release("3.6.0", s3=False)
    hits = []
    mock_github(monkeypatch, rel, {names[0]: make_image(ESP32, "3.6.0")}, hits)
    first = fw((await client.get(VC)).json())
    assert first[ESP32]["update_available"] is True
    n = len(hits)
    r = await client.post(IMPORT, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200
    n_after_import = len(hits)
    second = fw((await client.get(VC)).json())
    assert len(hits) == n_after_import  # served from cache, no new GitHub call
    assert n_after_import > n
    assert second[ESP32]["current_version"] == "3.6.0"
    assert second[ESP32]["update_available"] is False


@pytest.mark.asyncio
async def test_hint_only_reported_projects(auth_client, db_session, monkeypatch):
    from app.models import Device

    client, _ = auth_client
    rel, _ = release("3.6.0")
    mock_github(monkeypatch, rel, {})
    await add_device(db_session)
    assert set(fw((await client.get(VC)).json())) == {ESP32, S3}  # device without reported project
    db_session.add(Device(name="d2", device_type="scale", token_hash="y", firmware_project=S3))
    await db_session.commit()
    assert set(fw((await client.get(VC)).json())) == {S3}  # cache hit, fresh filter


@pytest.mark.asyncio
async def test_no_devices_no_firmware_updates(auth_client, monkeypatch):
    client, _ = auth_client
    rel, _ = release("3.6.0")
    mock_github(monkeypatch, rel, {})
    assert (await client.get(VC)).json()["firmware_updates"] == []


@pytest.mark.asyncio
async def test_only_deleted_or_inactive_devices_count_as_none(auth_client, db_session, monkeypatch):
    from datetime import datetime, timezone

    client, _ = auth_client
    rel, _ = release("3.6.0")
    mock_github(monkeypatch, rel, {})
    await add_device(db_session, name="gone", deleted_at=datetime.now(timezone.utc), firmware_project=S3)
    await add_device(db_session, name="off", is_active=False)
    assert (await client.get(VC)).json()["firmware_updates"] == []


@pytest.mark.asyncio
async def test_version_check_reports_firmware_auto_import(auth_client, db_session, monkeypatch):
    from app.models import AppSettings

    client, _ = auth_client
    rel, _ = release("3.6.0")
    mock_github(monkeypatch, rel, {})
    assert (await client.get(VC)).json()["firmware_auto_import"] is False
    row = await db_session.get(AppSettings, 1)
    if row is None:
        db_session.add(AppSettings(id=1, firmware_auto_import=True))
    else:
        row.firmware_auto_import = True
    await db_session.commit()
    assert (await client.get(VC)).json()["firmware_auto_import"] is True  # cache hit reads fresh


@pytest.mark.asyncio
async def test_update_check_default_on_and_round_trip(auth_client):
    client, csrf = auth_client
    url = "/api/v1/admin/app-settings/"
    assert (await client.get(url)).json()["firmware_update_check"] is True
    r = await client.put(url, json={"firmware_update_check": False}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200 and r.json()["firmware_update_check"] is False
    assert (await client.get(url)).json()["firmware_update_check"] is False
    r = await client.put(url, json={"firmware_update_check": True}, headers={"X-CSRF-Token": csrf})
    assert r.json()["firmware_update_check"] is True


@pytest.mark.asyncio
async def test_update_check_off_no_github_call_no_hints(auth_client, db_session, monkeypatch):
    from app.models import AppSettings

    client, csrf = auth_client
    await add_device(db_session)
    rel, _ = release("3.6.0")
    hits = []
    mock_github(monkeypatch, rel, {}, hits)
    url = "/api/v1/admin/app-settings/"
    await client.put(url, json={"firmware_update_check": False}, headers={"X-CSRF-Token": csrf})
    calls = []
    real = system_api._fetch_firmware_latest

    async def spy():
        calls.append(1)
        return await real()

    monkeypatch.setattr(system_api, "_fetch_firmware_latest", spy)
    body = (await client.get(VC)).json()
    assert body["firmware_update_check"] is False and body["firmware_updates"] == []
    assert calls == []
    body = (await client.get(VC)).json()  # cache hit path
    assert body["firmware_updates"] == [] and calls == []
    # turning it back on fetches lazily even though the cache is warm
    await client.put(url, json={"firmware_update_check": True}, headers={"X-CSRF-Token": csrf})
    body = (await client.get(VC)).json()
    assert body["firmware_update_check"] is True and len(calls) == 1
    assert fw(body)[ESP32]["update_available"] is True


@pytest.mark.asyncio
async def test_no_device_means_check_effectively_off(auth_client, db_session, monkeypatch):
    client, _ = auth_client
    rel, _ = release("3.6.0")
    mock_github(monkeypatch, rel, {})
    calls = []
    real = system_api._fetch_firmware_latest

    async def spy():
        calls.append(1)
        return await real()

    monkeypatch.setattr(system_api, "_fetch_firmware_latest", spy)
    url = "/api/v1/admin/app-settings/"
    s = (await client.get(url)).json()
    assert s["firmware_update_check"] is True and s["firmware_has_device"] is False  # stored stays true
    body = (await client.get(VC)).json()
    assert body["firmware_update_check"] is False and body["firmware_updates"] == [] and calls == []
    await add_device(db_session)
    assert (await client.get(url)).json()["firmware_has_device"] is True
    body = (await client.get(VC)).json()
    assert body["firmware_update_check"] is True and len(calls) == 1


def mock_system_github(monkeypatch, tag="v99.0.0"):
    hits = []

    def respond(request):
        url = str(request.url)
        hits.append(url)
        if url == system_api.GITHUB_SYSTEM_RELEASES_URL:
            return httpx.Response(200, json={"tag_name": tag})
        return httpx.Response(404)

    factory = httpx.AsyncClient
    monkeypatch.setattr(system_api.httpx, "AsyncClient", lambda **kw: factory(transport=httpx.MockTransport(respond), **kw))
    return hits


def system_hits(hits):
    return [h for h in hits if h == system_api.GITHUB_SYSTEM_RELEASES_URL]


@pytest.mark.asyncio
async def test_system_update_check_default_on(auth_client, monkeypatch):
    client, _ = auth_client
    hits = mock_system_github(monkeypatch)
    body = (await client.get(VC)).json()
    assert body["system_update_check"] is True and body["latest_version"] == "99.0.0" and body["update_available"] is True
    assert len(system_hits(hits)) == 1


@pytest.mark.asyncio
async def test_system_update_check_off_no_request_and_cache_honors_it(auth_client, monkeypatch):
    client, csrf = auth_client
    url = "/api/v1/admin/app-settings/"
    assert (await client.get(url)).json()["system_update_check"] is True
    r = await client.put(url, json={"system_update_check": False}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200 and r.json()["system_update_check"] is False
    hits = mock_system_github(monkeypatch)
    body = (await client.get(VC)).json()
    assert system_hits(hits) == []
    assert body["system_update_check"] is False and body["latest_version"] is None and body["update_available"] is False
    # warm cache from an earlier "on" state must not leak a version while off
    await client.put(url, json={"system_update_check": True}, headers={"X-CSRF-Token": csrf})
    body = (await client.get(VC)).json()
    assert body["update_available"] is True and len(system_hits(hits)) == 1
    await client.put(url, json={"system_update_check": False}, headers={"X-CSRF-Token": csrf})
    body = (await client.get(VC)).json()
    assert body["latest_version"] is None and body["update_available"] is False and body["system_update_check"] is False
    await client.put(url, json={"system_update_check": True}, headers={"X-CSRF-Token": csrf})
    assert (await client.get(VC)).json()["update_available"] is True
