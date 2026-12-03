"""News of the FilaMan-DB for the logged-in user (contract: docs/news.md).

Reading is open to every authenticated principal (rule "read == authenticated",
docs/permissions.md). Fetch problems never surface as errors.
"""

from fastapi import APIRouter, Response, status

from app.api.deps import DBSession, PrincipalDep
from app.services import news_service, news_stats_service

router = APIRouter(prefix="/news", tags=["News"])


@router.get("")
async def list_news(db: DBSession, principal: PrincipalDep):
    return await news_service.list_for_user(db, principal.user_id)


@router.post("/read-all", status_code=status.HTTP_204_NO_CONTENT)
async def read_all(db: DBSession, principal: PrincipalDep):
    items = await news_service.visible_items(db)
    ids = [i["id"] for i in items]
    await news_service.mark_read(db, principal.user_id, ids)
    if await news_stats_service.is_enabled(db):
        news_stats_service.report(ids, "read")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{news_id}/read", status_code=status.HTTP_204_NO_CONTENT)
async def read_one(news_id: int, db: DBSession, principal: PrincipalDep):
    if 0 <= news_id <= 2_147_483_647:
        await news_service.mark_read(db, principal.user_id, [news_id])
        if await _is_visible(db, news_id):
            news_stats_service.report([news_id], "read")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{news_id}/shown", status_code=status.HTTP_204_NO_CONTENT)
async def shown_one(news_id: int, db: DBSession, principal: PrincipalDep):
    if 0 <= news_id <= 2_147_483_647 and await _is_visible(db, news_id):
        news_stats_service.report([news_id], "shown")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _is_visible(db: DBSession, news_id: int) -> bool:
    """Only news of the current visible list are reported, and only when reporting is on."""
    if not await news_stats_service.is_enabled(db):
        return False
    return any(i["id"] == news_id for i in await news_service.visible_items(db))
