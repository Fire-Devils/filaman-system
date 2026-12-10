"""Read state of the news from the FilaMan-DB (contract: docs/news.md).

The news themselves are never stored here, only which user has read which news id.
Local to this installation, not part of a backup (user ids change on restore).
"""

from datetime import datetime

from sqlalchemy import ForeignKey, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TZDateTime


class NewsRead(Base):
    __tablename__ = "news_reads"

    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    news_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    read_at: Mapped[datetime] = mapped_column(TZDateTime(), default=func.now(), nullable=False)


class NewsReport(Base):
    """Anonymous counter reports already delivered to the FilaMan-DB (docs/news.md).

    One row per (news id, event); no user reference, no token.
    """

    __tablename__ = "news_reports"

    news_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    event: Mapped[str] = mapped_column(String(10), primary_key=True)
    sent_at: Mapped[datetime] = mapped_column(TZDateTime(), default=func.now(), nullable=False)
