"""
Pages crawlers dropped without the server taking them: from a queue of pages waiting to be
submitted that grew too long, or with a submission that failed.

One crawler doing that may have a slow connection; many on the same day means the server
isn't taking submissions fast enough. Each day keeps the pages dropped per user, so the admin
page can show both how many users dropped pages and whether one of them accounts for most.
"""

from datetime import date, timedelta
from typing import NamedTuple, Optional

import redis
from django.conf import settings

KEY = "crawler:dropped-pages:{day}"

KEPT_DAYS = 90

_redis: Optional[redis.Redis] = None


def get_redis() -> redis.Redis:
    global _redis
    if _redis is None:
        _redis = redis.from_url(settings.REDIS_URL, decode_responses=True)
    return _redis


class DroppedPagesDay(NamedTuple):
    day: date
    users: int
    pages: int
    top_user_id: Optional[int]
    top_user_pages: int


def record_dropped_pages(client: redis.Redis, user_id: int, dropped_pages: int, day: date) -> None:
    key = KEY.format(day=day.isoformat())
    pipeline = client.pipeline()
    pipeline.hincrby(key, str(user_id), dropped_pages)
    pipeline.expire(key, timedelta(days=KEPT_DAYS))
    pipeline.execute()


def read_dropped_pages(client: redis.Redis, today: date) -> list[DroppedPagesDay]:
    """Every kept day, newest first, including days nothing was dropped."""
    days = [today - timedelta(days=offset) for offset in range(KEPT_DAYS)]
    pipeline = client.pipeline()
    for day in days:
        pipeline.hgetall(KEY.format(day=day.isoformat()))
    by_day = pipeline.execute()
    return [_summarise(day, pages_by_user) for day, pages_by_user in zip(days, by_day, strict=True)]


def _summarise(day: date, pages_by_user: dict[str, str]) -> DroppedPagesDay:
    pages = {int(user_id): int(count) for user_id, count in pages_by_user.items()}
    top_user_id = max(pages, key=pages.__getitem__, default=None)
    return DroppedPagesDay(
        day=day,
        users=len(pages),
        pages=sum(pages.values()),
        top_user_id=top_user_id,
        top_user_pages=pages[top_user_id] if top_user_id is not None else 0,
    )
