"""Counting the pages crawlers drop because they cannot submit them as fast as they crawl them.

A crawler keeps the pages it has crawled in a queue until it submits them to us, and drops the
oldest once that queue is full (#709). One crawler doing that may just be one slow connection;
many doing it on the same day means the server is not keeping up. So what is kept, per UTC day,
is the pages dropped by each user and an estimate of how many distinct devices dropped any.

Users are counted exactly and devices estimated with a HyperLogLog: the device name is whatever
the crawler says it is, so a set of them would grow with every name a client cared to invent,
where a HyperLogLog stays the same size.
"""

from collections import defaultdict
from datetime import date

from redis import Redis

DROPPED_KEY = "crawler-queue-overflow:{date}"
DEVICES_KEY = "crawler-queue-overflow-devices:{date}"

# Ninety days, long enough to see whether a fix on our side made a difference. Production Redis
# runs allkeys-lru (see mwmbl/indexer/blacklist_snapshot.py), so this is a ceiling and not a promise.
EXPIRE_SECONDS = 60 * 60 * 24 * 90


def record_queue_overflow(redis: Redis, day: date, user_id: int, device_name: str, dropped: int) -> None:
    dropped_key = DROPPED_KEY.format(date=day)
    devices_key = DEVICES_KEY.format(date=day)
    pipeline = redis.pipeline()
    pipeline.hincrby(dropped_key, str(user_id), dropped)
    pipeline.expire(dropped_key, EXPIRE_SECONDS)
    pipeline.pfadd(devices_key, f"{user_id}:{device_name}")
    pipeline.expire(devices_key, EXPIRE_SECONDS)
    pipeline.execute()


def read_queue_overflow(redis: Redis, days: list[date]) -> dict[date, dict]:
    """For each of `days`, the pages dropped by each user id and the estimated devices that dropped any."""
    pipeline = redis.pipeline()
    for day in days:
        pipeline.hgetall(DROPPED_KEY.format(date=day))
        pipeline.pfcount(DEVICES_KEY.format(date=day))
    replies = pipeline.execute()

    overflow = {}
    for day, dropped_by_user, devices in zip(days, replies[0::2], replies[1::2]):
        overflow[day] = {
            "dropped_by_user": {int(user_id): int(dropped) for user_id, dropped in dropped_by_user.items()},
            "devices": devices,
        }
    return overflow


def dropped_by_user_over(overflow: dict[date, dict]) -> dict[int, int]:
    totals = defaultdict(int)
    for counts in overflow.values():
        for user_id, dropped in counts["dropped_by_user"].items():
            totals[user_id] += dropped
    return dict(totals)
