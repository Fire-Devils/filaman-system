"""Release notes of the ESP32 scale firmware, loaded live from the firmware repository.

Primary source is ``changelog.json`` in the ESP repo (structured, per language), the GitHub
releases are the fallback for versions missing there. The last good copy of each source is
kept in ``DATA_DIR/firmware_changelog.json``, which doubles as the cache across workers.
"""

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import Iterable
from typing import Any

import httpx
from pydantic import BaseModel, ValidationError, field_validator

from app.core.config import DATA_DIR
from app.services.plugin_service import version_key

logger = logging.getLogger(__name__)

CHANGELOG_URL = "https://raw.githubusercontent.com/Fire-Devils/FilaMan-System-ESP32/main/changelog.json"
RELEASES_URL = "https://api.github.com/repos/Fire-Devils/FilaMan-System-ESP32/releases?per_page=50"

TIMEOUT = 10.0
TOTAL_TIMEOUT = 20.0
MAX_CHANGELOG_BYTES = 256 * 1024
MAX_RELEASES_BYTES = 1024 * 1024
TTL_SECONDS = 6 * 3600
RETRY_SECONDS = 10 * 60
MAX_TEXT = 4000
MAX_BODY = 8000
MIN_RELEASE_VERSION = (4, 0, 0)

VERSION_RE = re.compile(r"^\d+\.\d+\.\d+([.+-][0-9A-Za-z.+-]+)?$")
_LANG_RE = re.compile(r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})?$")

_lock = asyncio.Lock()


def cache_path():
    return DATA_DIR / "firmware_changelog.json"


class _FetchError(Exception):
    pass


class _Change(BaseModel):
    type: str
    text: str

    @field_validator("type")
    @classmethod
    def _type(cls, value: str) -> str:
        value = value.strip().lower()
        if not value or len(value) > 20:
            raise ValueError("type")
        return value

    @field_validator("text")
    @classmethod
    def _text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("text")
        return value[:MAX_TEXT]


class _Version(BaseModel):
    version: str
    date: str | None = None
    changes: dict[str, list[Any]]

    @field_validator("version")
    @classmethod
    def _version(cls, value: str) -> str:
        value = value.strip()
        if not VERSION_RE.fullmatch(value):
            raise ValueError("version")
        return value

    @field_validator("date", mode="before")
    @classmethod
    def _date(cls, value: Any) -> str | None:
        return value[:32] if isinstance(value, str) and value else None


def parse_changelog(data: Any) -> list[dict]:
    """Validate changelog.json leniently; malformed single entries are dropped."""
    raw = data.get("versions") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        raise _FetchError("unexpected changelog format")
    entries: dict[str, dict] = {}
    for item in raw:
        try:
            parsed = _Version.model_validate(item)
        except ValidationError:
            continue
        changes: dict[str, list[dict]] = {}
        for lang, rows in parsed.changes.items():
            if not _LANG_RE.fullmatch(lang):
                continue
            valid = []
            for row in rows:
                try:
                    valid.append(_Change.model_validate(row).model_dump())
                except ValidationError:
                    continue
            if valid:
                changes[lang.lower()] = valid
        if changes and parsed.version not in entries:
            entries[parsed.version] = {"version": parsed.version, "date": parsed.date, "changes": changes, "body": None}
    return list(entries.values())


def parse_releases(data: Any) -> list[dict]:
    if not isinstance(data, list):
        raise _FetchError("unexpected releases format")
    entries: dict[str, dict] = {}
    for item in data:
        if not isinstance(item, dict) or item.get("draft") or item.get("prerelease"):
            continue
        tag = item.get("tag_name")
        if not isinstance(tag, str):
            continue
        version = tag.strip().removeprefix("v").removeprefix("V")
        if not VERSION_RE.fullmatch(version) or version_key(version)[:3] < MIN_RELEASE_VERSION:
            continue
        body = item.get("body")
        body = body.strip()[:MAX_BODY] if isinstance(body, str) else ""
        published = item.get("published_at")
        date = published[:10] if isinstance(published, str) and published else None
        entries.setdefault(version, {"version": version, "date": date, "changes": {}, "body": body or None})
    return list(entries.values())


async def _fetch_json(client: httpx.AsyncClient, url: str, cap: int) -> Any:
    try:
        async with (
            asyncio.timeout(TOTAL_TIMEOUT),
            client.stream("GET", url, follow_redirects=False, headers={"Accept": "application/json"}) as response,
        ):
            if response.status_code != 200:
                raise _FetchError(f"HTTP {response.status_code}")
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > cap:
                    raise _FetchError("response too large")
        return json.loads(bytes(data))
    except _FetchError:
        raise
    except (httpx.HTTPError, TimeoutError, ValueError) as exc:
        raise _FetchError(str(exc) or exc.__class__.__name__) from exc


def _empty_source() -> dict:
    return {"entries": [], "fetched_at": 0.0, "attempt_at": 0.0, "ok": True}


def _load_state() -> dict:
    state = {"changelog": _empty_source(), "releases": _empty_source()}
    try:
        stored = json.loads(cache_path().read_text(encoding="utf-8"))
        for name in state:
            src = stored["sources"][name]
            entries = src["entries"]
            if not isinstance(entries, list):
                continue
            state[name] = {
                "entries": [e for e in entries if isinstance(e, dict) and isinstance(e.get("version"), str) and isinstance(e.get("changes"), dict)],
                "fetched_at": float(src.get("fetched_at") or 0),
                "attempt_at": float(src.get("attempt_at") or 0),
                "ok": bool(src.get("ok", True)),
            }
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return state


def _save_state(state: dict) -> None:
    path = cache_path()
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"fetched_at": max(s["fetched_at"] for s in state.values()), "sources": state}
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        logger.warning("Could not persist firmware changelog cache", exc_info=True)
        try:
            tmp.unlink()
        except OSError:
            pass


def merge(changelog: list[dict], releases: list[dict]) -> list[dict]:
    merged = {e["version"]: e for e in releases}
    merged.update({e["version"]: e for e in changelog})  # structured entries win
    return sorted(merged.values(), key=lambda e: version_key(e["version"]), reverse=True)


def _wanted(state: dict, required: set[str], now: float, name: str) -> bool:
    src = state[name]
    if now - src["attempt_at"] < RETRY_SECONDS:
        return False
    if now - src["fetched_at"] > TTL_SECONDS:
        return True
    known = {e["version"] for s in state.values() for e in s["entries"]}
    return bool(required - known)


async def get_changelog(required: Iterable[str] = ()) -> tuple[list[dict], bool]:
    """Return (versions newest first, stale). Never raises on network or cache problems."""
    wanted_versions = {v for v in required if isinstance(v, str) and VERSION_RE.fullmatch(v)}
    async with _lock:
        now = time.time()
        state = _load_state()
        todo = [
            (name, url, cap, parse)
            for name, url, cap, parse in (
                ("changelog", CHANGELOG_URL, MAX_CHANGELOG_BYTES, parse_changelog),
                ("releases", RELEASES_URL, MAX_RELEASES_BYTES, parse_releases),
            )
            if _wanted(state, wanted_versions, now, name)
        ]
        if todo:
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                for name, url, cap, parse in todo:
                    src = state[name]
                    src["attempt_at"] = now
                    try:
                        src["entries"] = parse(await _fetch_json(client, url, cap))
                        src["fetched_at"] = now
                        src["ok"] = True
                    except _FetchError as exc:
                        logger.info("Firmware changelog source %s unavailable: %s", name, exc)
                        src["ok"] = False
            _save_state(state)
    stale = not all(s["ok"] for s in state.values())
    return merge(state["changelog"]["entries"], state["releases"]["entries"]), stale
