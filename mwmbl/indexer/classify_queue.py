"""The hand-off between indexing and the page classifier (see mwmbl.page_classification).

Indexing runs inside POST /results, and a classifier may be an external API, so the documents
it writes, and the results search shows, are queued here and classified by a background task
(mwmbl.background.classify_pages_from_queue) rather than on the request.

Queueing works like the purge queue's, and for the same reasons: a Redis SET, so a page indexed
twice before the task runs is one entry; a cap, so a stalled task can't grow it without bound;
and no exception escapes, so a Redis failure can't fail a submission. An entry lost that way is
classified the next time its page is indexed. A full queue drops what is indexed until it drains,
so it is not a guarantee that every page is classified; a moderator's block still is.
"""

import threading
import time
from collections import OrderedDict
from logging import getLogger
from typing import Iterable, Optional

import redis

from mwmbl.indexer.purge_queue import document_payload, documents_from_payloads, get_redis
from mwmbl.tinysearchengine.indexer import Document
from mwmbl.traffic import get_redis as get_search_redis

logger = getLogger(__name__)

CLASSIFY_QUEUE_KEY = "page-classification:queue"
MAX_QUEUE_SIZE = 100_000

# Search queues the results it shows, and a popular query shows the same ones all day. This
# remembers what this process has queued, so it asks Redis again only once a day per URL.
_RECENTLY_QUEUED_TTL = 24 * 60 * 60
_MAX_RECENTLY_QUEUED = 50_000
_recently_queued: "OrderedDict[str, float]" = OrderedDict()
_recently_queued_lock = threading.Lock()


def enqueue_for_classification(documents: Iterable[Document], redis_client: Optional[redis.Redis] = None) -> int:
    """Queue these documents to be classified. Returns the number of new entries. Never raises."""
    payloads = list(dict.fromkeys(document_payload(document) for document in documents))
    if not payloads:
        return 0

    try:
        client = redis_client if redis_client is not None else get_redis()
        if client.scard(CLASSIFY_QUEUE_KEY) >= MAX_QUEUE_SIZE:
            logger.warning(
                "Page classification queue is full (%d); dropping %d documents", MAX_QUEUE_SIZE, len(payloads)
            )
            return 0
        return client.sadd(CLASSIFY_QUEUE_KEY, *payloads)
    except Exception:
        logger.warning("Could not enqueue %d documents for classification", len(payloads), exc_info=True)
        return 0


def drain_classification_queue(limit: int, redis_client: Optional[redis.Redis] = None) -> list[Document]:
    """Remove and return up to `limit` queued documents."""
    client = redis_client if redis_client is not None else get_redis()
    payloads = client.spop(CLASSIFY_QUEUE_KEY, limit) or []
    return documents_from_payloads(payloads)


def enqueue_shown_for_classification(documents: list[Document], redis_client: Optional[redis.Redis] = None) -> int:
    """Queue search results to be classified, unless this process has queued them today.

    This is how pages indexed before the classifier existed are reached: the ones people see
    first. Never raises, and uses the search path's Redis client, whose timeouts are short
    enough that a stalled Redis can't hold up a search.
    """
    now = time.monotonic()
    with _recently_queued_lock:
        while _recently_queued and now - next(iter(_recently_queued.values())) >= _RECENTLY_QUEUED_TTL:
            _recently_queued.popitem(last=False)
        unqueued = [document for document in documents if document.url not in _recently_queued]
        for document in unqueued:
            _recently_queued[document.url] = now
        while len(_recently_queued) > _MAX_RECENTLY_QUEUED:
            _recently_queued.popitem(last=False)

    client = redis_client if redis_client is not None else get_search_redis()
    added = enqueue_for_classification(unqueued, client)
    if not added:
        # Failed, full, or already waiting: either way, try again on the next search rather than tomorrow.
        with _recently_queued_lock:
            for document in unqueued:
                _recently_queued.pop(document.url, None)
    return added
