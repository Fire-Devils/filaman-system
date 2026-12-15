"""Release notes of FilaMan itself, loaded live from the upstream repository.

Lets the admin changelog show what not-yet-installed versions bring. The last good copy is kept
in ``DATA_DIR/system_changelog.json``, which doubles as the cache across workers.
"""

import asyncio
import json
import logging
import os
import time
from collections.abc import Iterable

import httpx

from app.core.config import DATA_DIR
from app.services.firmware_changelog import VERSION_RE, _fetch_json, _FetchError, parse_changelog
from app.services.plugin_service import version_key

logger = logging.getLogger(__name__)

CHANGELOG_URL = "https://raw.githubusercontent.com/Fire-Devils/filaman-system/main/frontend/src/changelog.json"
TIMEOUT = 10.0
TTL_SECONDS = 6 * 3600
RETRY_SECONDS = 10 * 60
# The app's changelog.json grows with every release (263 KB at 3.11.3), so it gets more room
# than the firmware changelog.
MAX_CHANGELOG_BYTES = 4 * 1024 * 1024

_lock = asyncio.Lock()


def cache_path():
    return DATA_DIR / "system_changelog.json"


def _load_state() -> dict:
    state = {"entries": [], "fetched_at": 0.0, "attempt_at": 0.0, "ok": True}
    try:
        stored = json.loads(cache_path().read_text(encoding="utf-8"))
        entries = stored["entries"]
        if isinstance(entries, list):
            state = {
                "entries": [
                    e
                    for e in entries
                    if isinstance(e, dict) and isinstance(e.get("version"), str) and isinstance(e.get("changes"), dict)
                ],
                "fetched_at": float(stored.get("fetched_at") or 0),
                "attempt_at": float(stored.get("attempt_at") or 0),
                "ok": bool(stored.get("ok", True)),
            }
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return state


def _save_state(state: dict) -> None:
    path = cache_path()
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(state), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        logger.warning("Could not persist system changelog cache", exc_info=True)
        try:
            tmp.unlink()
        except OSError:
            pass


async def get_changelog(required: Iterable[str] = ()) -> tuple[list[dict], bool]:
    """Return (versions newest first, stale). Never raises on network or cache problems."""
    wanted = {v for v in required if isinstance(v, str) and VERSION_RE.fullmatch(v)}
    async with _lock:
        now = time.time()
        state = _load_state()
        known = {e["version"] for e in state["entries"]}
        due = now - state["fetched_at"] > TTL_SECONDS or bool(wanted - known)
        if now - state["attempt_at"] >= RETRY_SECONDS and due:
            state["attempt_at"] = now
            try:
                async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                    state["entries"] = parse_changelog(await _fetch_json(client, CHANGELOG_URL, MAX_CHANGELOG_BYTES))
                state["fetched_at"] = now
                state["ok"] = True
            except _FetchError as exc:
                logger.info("System changelog unavailable: %s", exc)
                state["ok"] = False
            _save_state(state)
    entries = [e for e in state["entries"] if VERSION_RE.fullmatch(e["version"])]
    return sorted(entries, key=lambda e: version_key(e["version"]), reverse=True), not state["ok"]
