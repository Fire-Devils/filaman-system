"""Anonymous news counters, reported to the FilaMan-DB (contract: docs/news.md).

Per news and event ("shown", "read") one token is sent:
``hex(HMAC-SHA256(support_key, "filaman-news:" + news_id))``. The request carries no
instance header, no support key and no user data. The key, the instance ID and the
token are never logged. Sending runs in the background and never raises towards the user.
"""

import asyncio
import hashlib
import hmac
import logging
import time

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core import database
from app.core.config import settings
from app.core.fdb_http import installed_version
from app.models import AppSettings, NewsReport
from app.services import support_service

logger = logging.getLogger(__name__)

TIMEOUT = 5.0
RETRY_SECONDS = 300
DONE_STATUSES = (204, 404, 422)  # 404/422: the FilaMan-DB will never accept it, do not retry
EVENTS = ("shown", "read")

_last_attempt: dict[tuple[int, str], float] = {}
_running: set[tuple[int, str]] = set()
_tasks: set[asyncio.Task] = set()


def reset_state() -> None:
    _last_attempt.clear()
    _running.clear()


def make_token(key: str, news_id: int) -> str:
    return hmac.new(key.encode(), f"filaman-news:{news_id}".encode(), hashlib.sha256).hexdigest()


async def is_enabled(db) -> bool:
    row = (
        await db.execute(
            select(AppSettings.news_enabled, AppSettings.news_stats_enabled).where(AppSettings.id == 1)
        )
    ).first()
    return True if row is None else bool(row[0]) and bool(row[1])


async def _post(news_id: int, event: str, token: str) -> int:
    url = f"{settings.filamentdb_url.rstrip('/')}/api/v1/news/{news_id}/stats"
    headers = {"User-Agent": f"FilaMan/{installed_version()}"}
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        response = await client.post(url, json={"event": event, "token": token}, headers=headers, follow_redirects=False)
    return response.status_code


async def _deliver(news_ids: list[int], wanted: tuple[str, ...]) -> None:
    async with database.async_session_maker() as db:
        if not await is_enabled(db):
            return
        done = {(r[0], r[1]) for r in (await db.execute(select(NewsReport.news_id, NewsReport.event))).all()}
        key: str | None = None
        for news_id in dict.fromkeys(news_ids):
            for event in EVENTS[: EVENTS.index(wanted[-1]) + 1]:
                if (news_id, event) in done:
                    continue
                slot = (news_id, event)
                now = time.time()
                if slot in _running or now - _last_attempt.get(slot, -RETRY_SECONDS) < RETRY_SECONDS:
                    break  # read must not overtake shown
                _last_attempt[slot] = now
                _running.add(slot)
                try:
                    if key is None:
                        key = (await support_service.get_credentials(db)).key
                    status = await _post(news_id, event, make_token(key, news_id))
                    if status not in DONE_STATUSES:
                        logger.info("News report not accepted (HTTP %s)", status)
                        break
                    db.add(NewsReport(news_id=news_id, event=event))
                    try:
                        await db.commit()
                    except IntegrityError:
                        await db.rollback()
                except Exception as exc:  # noqa: BLE001 - never disturbs the user
                    await db.rollback()
                    logger.info("News report failed: %s", type(exc).__name__)
                    break
                finally:
                    _running.discard(slot)


async def _safe_deliver(news_ids: list[int], wanted: tuple[str, ...]) -> None:
    try:
        await _deliver(news_ids, wanted)
    except Exception as exc:  # noqa: BLE001
        logger.info("News report failed: %s", type(exc).__name__)


def _spawn(coro) -> None:
    task = asyncio.get_running_loop().create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def report(news_ids: list[int], event: str) -> None:
    """Fire and forget; ``read`` implies ``shown``. Call only for news of the visible list."""
    if news_ids and event in EVENTS:
        _spawn(_safe_deliver(list(news_ids), (event,) if event == "shown" else EVENTS))
