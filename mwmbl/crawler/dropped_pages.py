"""
Pages crawlers dropped because too many were waiting to be submitted.

The crawler holds crawled pages until it submits them and drops the oldest once its queue is
full. One crawler doing that may have a slow connection; many on the same day means the server
isn't taking submissions fast enough. So each day keeps the total dropped and which users
dropped any, and the admin page shows both.
"""

from datetime import date, timedelta
from typing import NamedTuple, Optional

import redis
from django.conf import settings

PAGES_KEY = "crawler:dropped-pages:{day}"
USERS_KEY = "crawler:dropped-pages-users:{day}"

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


def record_dropped_pages(client: redis.Redis, user_id: int, dropped_pages: int, day: date) -> None:
    pages_key = PAGES_KEY.format(day=day.isoformat())
    users_key = USERS_KEY.format(day=day.isoformat())
    expire_seconds = int(timedelta(days=KEPT_DAYS).total_seconds())
    pipeline = client.pipeline()
    pipeline.incrby(pages_key, dropped_pages)
    pipeline.sadd(users_key, user_id)
    pipeline.expire(pages_key, expire_seconds)
    pipeline.expire(users_key, expire_seconds)
    pipeline.execute()


def read_dropped_pages(client: redis.Redis, today: date) -> list[DroppedPagesDay]:
    """Every kept day, newest first, including days nothing was dropped."""
    days = [today - timedelta(days=offset) for offset in range(KEPT_DAYS)]
    pipeline = client.pipeline()
    for day in days:
        pipeline.get(PAGES_KEY.format(day=day.isoformat()))
        pipeline.scard(USERS_KEY.format(day=day.isoformat()))
    replies = pipeline.execute()
    pages_replies = replies[0::2]
    users_replies = replies[1::2]
    return [
        DroppedPagesDay(day=day, users=users, pages=int(pages or 0))
        for day, pages, users in zip(days, pages_replies, users_replies, strict=True)
    ]
