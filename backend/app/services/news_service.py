"""News from the FilaMan-DB (contract: docs/news.md).

The public endpoint of the FilaMan-DB is fetched without any instance information and
cached in memory for one hour. Target rules (app version, required plugin) are applied
locally. A failed fetch keeps the last good result; without one the list is empty.
Nothing here ever raises on network or data problems.
"""

import asyncio
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.fdb_http import installed_version
from app.models import AppSettings, InstalledPlugin, NewsRead

logger = logging.getLogger(__name__)

TTL_SECONDS = 3600
RETRY_SECONDS = 300
TIMEOUT = 5.0
MAX_BYTES = 1024 * 1024
MAX_ITEMS = 50
TYPES = ("info", "plugin", "release", "important")

_SEMVER_RE = re.compile(r"^(\d{1,6})\.(\d{1,6})\.(\d{1,6})$")
_APP_VERSION_RE = re.compile(r"^(\d{1,6})\.(\d{1,6})\.(\d{1,6})")
_PLUGIN_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,50}$")

_lock = asyncio.Lock()
_cache: dict[str, Any] = {"items": [], "fetched_at": 0.0, "attempt_at": 0.0}


def reset_cache() -> None:
    _cache.update(items=[], fetched_at=0.0, attempt_at=0.0)


def _texts(value: Any, *, required: bool, min_len: int, max_len: int, multiline: bool) -> dict[str, str] | None:
    if not isinstance(value, dict):
        raise ValueError("texts")
    out: dict[str, str] = {}
    for lang, text in value.items():
        if not isinstance(lang, str) or not re.fullmatch(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})?", lang):
            continue
        if not isinstance(text, str):
            continue
        text = text.strip()
        if not multiline and "\n" in text:
            text = " ".join(text.split())
        if len(text) < min_len or len(text) > max_len:
            continue
        out[lang.lower()] = text
    if required and not ("de" in out and "en" in out):
        raise ValueError("de/en missing")
    return out or None


def _semver(value: Any) -> tuple[int, int, int] | None:
    if value is None:
        return None
    match = _SEMVER_RE.fullmatch(value.strip()) if isinstance(value, str) else None
    if not match:
        raise ValueError("version")
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _valid_link(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if len(value) > 2048 or any(ch.isspace() or ord(ch) < 32 for ch in value):
        return None
    if value.startswith("https://") and len(value) > len("https://"):
        return value
    if value.startswith("/") and not value.startswith("//") and "\\" not in value:
        return value
    return None


def _date(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_item(raw: Any) -> dict | None:
    """Validate one news item; ``None`` if it is unusable."""
    if not isinstance(raw, dict):
        return None
    try:
        news_id = raw.get("id")
        if isinstance(news_id, bool) or not isinstance(news_id, int) or news_id < 0:
            return None
        news_type = raw.get("type")
        title = _texts(raw.get("title"), required=True, min_len=1, max_len=120, multiline=False)
        body = _texts(raw.get("body"), required=True, min_len=0, max_len=4000, multiline=True)
        min_version = _semver(raw.get("min_version"))
        max_version = _semver(raw.get("max_version"))
        plugin = raw.get("requires_plugin")
        if plugin is not None and (not isinstance(plugin, str) or not _PLUGIN_KEY_RE.fullmatch(plugin)):
            return None
        link_url = _valid_link(raw.get("link_url"))
        link_label = None
        if link_url and isinstance(raw.get("link_label"), dict):
            link_label = _texts(raw["link_label"], required=False, min_len=1, max_len=60, multiline=False)
        return {
            "id": news_id,
            "type": news_type if news_type in TYPES else "info",
            "title": title,
            "body": body,
            "link_url": link_url,
            "link_label": link_label,
            "min_version": raw.get("min_version"),
            "max_version": raw.get("max_version"),
            "requires_plugin": plugin,
            "published_at": _date(raw.get("published_at")),
            "expires_at": _date(raw.get("expires_at")),
            "updated_at": _date(raw.get("updated_at")),
            "_min": min_version,
            "_max": max_version,
        }
    except (ValueError, TypeError, AttributeError):
        return None


def parse_items(data: Any) -> list[dict]:
    raw = data.get("items") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        raise ValueError("unexpected news format")
    items = [item for item in (parse_item(r) for r in raw[:MAX_ITEMS]) if item]
    return items


async def _fetch() -> list[dict]:
    url = f"{settings.filamentdb_url.rstrip('/')}/api/v1/news"
    headers = {"User-Agent": f"FilaMan/{installed_version()}", "Accept": "application/json"}
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        response = await client.get(url, headers=headers, follow_redirects=False)
    if response.status_code != 200:
        raise ValueError(f"HTTP {response.status_code}")
    if len(response.content) > MAX_BYTES:
        raise ValueError("response too large")
    return parse_items(response.json())


async def fetch_cached() -> list[dict]:
    """All parsed news (unfiltered), refreshed at most hourly. Never raises."""
    async with _lock:
        now = time.time()
        stale = now - _cache["fetched_at"] > TTL_SECONDS
        if stale and now - _cache["attempt_at"] >= RETRY_SECONDS:
            _cache["attempt_at"] = now
            try:
                _cache["items"] = await _fetch()
                _cache["fetched_at"] = now
            except Exception as exc:  # noqa: BLE001 - the FilaMan-DB must never break the app
                logger.info("News unavailable: %s", exc)
        return list(_cache["items"])


def app_version_tuple() -> tuple[int, int, int] | None:
    match = _APP_VERSION_RE.match(installed_version())
    return (int(match.group(1)), int(match.group(2)), int(match.group(3))) if match else None


def filter_items(items: list[dict], app_version: tuple[int, int, int] | None, plugins: set[str], now: datetime) -> list[dict]:
    visible = []
    for item in items:
        low, high = item["_min"], item["_max"]
        if (low or high) and app_version is None:
            continue
        if low and app_version < low:
            continue
        if high and app_version > high:
            continue
        if item["requires_plugin"] and item["requires_plugin"] not in plugins:
            continue
        expires = item["expires_at"]
        if expires and datetime.fromisoformat(expires.replace("Z", "+00:00")) <= now:
            continue
        visible.append(item)
    return visible


async def is_enabled(db: AsyncSession) -> bool:
    value = await db.scalar(select(AppSettings.news_enabled).where(AppSettings.id == 1))
    return True if value is None else bool(value)


async def visible_items(db: AsyncSession) -> list[dict]:
    """Fetched news that apply to this installation (empty when switched off)."""
    if not await is_enabled(db):
        return []
    items = await fetch_cached()
    if not items:
        return []
    plugins = set(
        (await db.scalars(select(InstalledPlugin.plugin_key).where(InstalledPlugin.is_active.is_(True)))).all()
    )
    return filter_items(items, app_version_tuple(), plugins, datetime.now(timezone.utc))


def public_item(item: dict, read: bool) -> dict:
    out = {k: v for k, v in item.items() if not k.startswith("_")}
    out["read"] = read
    return out


async def read_ids(db: AsyncSession, user_id: int | None) -> set[int]:
    if user_id is None:
        return set()
    return set((await db.scalars(select(NewsRead.news_id).where(NewsRead.user_id == user_id))).all())


async def list_for_user(db: AsyncSession, user_id: int | None) -> dict:
    enabled = await is_enabled(db)
    items = await visible_items(db) if enabled else []
    read = await read_ids(db, user_id)
    result = [public_item(i, i["id"] in read) for i in items]
    return {"enabled": enabled, "items": result, "unread_count": sum(1 for i in result if not i["read"])}


async def mark_read(db: AsyncSession, user_id: int | None, news_ids: list[int]) -> None:
    if user_id is None or not news_ids:
        return
    known = await read_ids(db, user_id)
    for news_id in dict.fromkeys(news_ids):
        if news_id in known:
            continue
        db.add(NewsRead(user_id=user_id, news_id=news_id))
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()  # A parallel request marked it already.
