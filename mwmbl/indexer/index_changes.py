"""Records the documents added to or changed in the search index, for incremental dumps.

The index is dumped to B2 in full once a month (mwmbl.indexer.dump), so anything indexed
between two dumps is lost if the index has to be restored from the last one. Every write
to an index page goes through _OpenPage.store(), and that calls record_index_changes with
the documents the write added or changed, which appends them to a Redis stream. An hourly
flush (a later change) writes the stream out to B2 as change files and trims what it has
written, and a restore replays those change files onto the last full dump.

What is recorded is each document as stored, for every document a write added or changed.
Removals are not recorded - a purge, a reverted curation, or the tail that falls off a full
page - so a restore can bring back documents that were removed since the last full dump,
until the next one. The semantics are at-least-once - the flush may write an entry twice if
it fails between uploading and trimming - which is harmless, because replaying a document
that is already on its page changes nothing.

Only the search index is recorded. The external results cache is a TinyIndex of its own
and is disposable, so it is left out.

Recording must never be able to fail indexing. A Redis failure is logged and the write
carries on; the changes it would have recorded are lost from the incremental dump, and are
back at the next full one. Production Redis runs allkeys-lru, so under memory pressure it
could evict the stream itself, with the same consequence. That is an accepted risk: the
hourly flush keeps the stream small and recently touched, which is what LRU spares.
"""

import json
from logging import getLogger
from pathlib import Path
from typing import Optional

import redis
from django.conf import settings

from mwmbl.tinysearchengine.indexer import Document, TinyIndex, add_store_listener

logger = getLogger(__name__)


# A safety bound for when the flush is not running, so the stream cannot grow until Redis
# runs out of memory and evicts everything else along with it. An entry is a few hundred
# bytes, so this is a few hundred MB at most, and many hours of indexing at the rates we
# see. Past it the oldest changes are dropped, and are back at the next full dump. "~" lets
# Redis trim whole stream nodes at a time, which is much cheaper than an exact cap.
MAX_STREAM_LENGTH = 1_000_000


def stream_key(index_name: str) -> str:
    return f"index-changes:{index_name}"


# Short, because this runs while the page's lock is held and on the request path (curation,
# POST /crawler/results). A Redis that hangs should cost each write a fraction of a second,
# not django-redis's 5 s - or no timeout at all.
REDIS_CONNECT_TIMEOUT_SECONDS = 0.1
REDIS_TIMEOUT_SECONDS = 0.5

_redis: Optional[redis.Redis] = None


def get_redis() -> redis.Redis:
    global _redis
    if _redis is None:
        _redis = redis.from_url(
            settings.REDIS_URL,
            socket_connect_timeout=REDIS_CONNECT_TIMEOUT_SECONDS,
            socket_timeout=REDIS_TIMEOUT_SECONDS,
            decode_responses=True,
        )
    return _redis


def register_index_change_recorder():
    """Record writes to the search index, if RECORD_INDEX_CHANGES is on. Run at startup.

    The whole path rather than the file name: a scratch or rebuilt index may share the
    search index's name in another directory.
    """
    if settings.RECORD_INDEX_CHANGES:
        add_store_listener(Path(settings.DATA_PATH) / settings.INDEX_NAME, record_index_changes)


def record_index_changes(index: TinyIndex, page_index: int, documents: list[Document]):
    """Append these documents, just stored on this page, to the index's change stream.

    Each entry has `page`, the page index, and `doc`, the JSON of Document.as_tuple() -
    exactly what the page holds. The entry ID is the time it was recorded, in ms.
    """
    key = stream_key(settings.INDEX_NAME)
    try:
        pipeline = get_redis().pipeline(transaction=False)
        for document in documents:
            fields = {"page": page_index, "doc": json.dumps(document.as_tuple())}
            pipeline.xadd(key, fields, maxlen=MAX_STREAM_LENGTH, approximate=True)
        pipeline.execute()
    except redis.RedisError:
        logger.warning("Could not record %d index changes on page %d", len(documents), page_index, exc_info=True)
