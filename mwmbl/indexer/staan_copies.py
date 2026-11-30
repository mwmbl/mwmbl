"""Combined Search's copies of Staan results, buffered in Redis and uploaded to the crawl bucket once an hour.

Combined Search indexes Staan's results as crawled pages are, under the terms of their own text, so a copy is just
the document: the query is nowhere in it. An object per search would still list the pages Staan returned for one
query, in Staan's order, with the second it was searched, which says much of what the query was. So each document
goes into a Redis hash keyed by its URL, and upload_staan_copies takes the whole hash once an hour, once at least
MIN_WRITES searches have added to it, and uploads it shuffled, as one object, whose time is the upload's. No entry
carries the query, the user, the time of the search or Staan's rank, and a URL is kept once, with the first snippet
buffered, however many searches return it, so the object does not say how often anything was searched either.

Buffering must never affect a search, as with mwmbl.indexer.purge_queue: a Redis failure is logged and swallowed, and
MAX_BUFFER_SIZE bounds the hash. Losing entries, to a failure or to production Redis's allkeys-lru eviction, is
harmless: the copies are in the index, and are written again by the next search that returns them.

Each entry is an IndexedDocument, the document exactly as Combined Search handed it to index_documents. A replay hands
them to it again, as for seed and image results: index_documents(documents, index_path).
"""

import dataclasses
import json
import random
from datetime import datetime
from logging import getLogger
from typing import Iterable

from django_redis import get_redis_connection

from mwmbl.crawler.bucket import IndexedDocument, IndexedDocuments, upload_object
from mwmbl.tinysearchengine.indexer import Document

logger = getLogger(__name__)

BUFFER_KEY = "staan-copies:buffer"
# How many index writes added a new URL to the buffer, so that the upload can wait for enough of them. A write that
# adds nothing new does not count: one query searched again and again would otherwise upload only that query's pages.
# None of this is atomic: a write racing an upload can leave the count one out, which at most moves an upload by an
# hour, and concurrent writes can each pass the size check, which overshoots MAX_BUFFER_SIZE by a few entries.
WRITES_KEY = "staan-copies:writes"

MAX_BUFFER_SIZE = 100_000
# Fewer writes than this in an hour, and the object would come close to telling which pages each search returned.
MIN_WRITES = 10

STAAN_RESULTS = "staan-results"
COMBINED_SEARCH_FOLDER = "combined-search"


def _entry(document: Document) -> str:
    return json.dumps(dataclasses.asdict(document), sort_keys=True)


def buffer_staan_copies(documents: Iterable[Document]) -> None:
    """Buffer the documents an index write stored, one entry per URL. Never raises."""
    entries = {document.url: _entry(document) for document in documents}
    if not entries:
        return
    try:
        _buffer(entries)
    except Exception:
        logger.warning("Could not buffer %d Staan copies for the crawl bucket", len(entries), exc_info=True)


def _buffer(entries: dict[str, str]) -> None:
    redis = get_redis_connection("default")
    buffer_size = redis.hlen(BUFFER_KEY)
    if buffer_size >= MAX_BUFFER_SIZE:
        logger.warning("The Staan copy buffer is full (%d); dropping %d copies", MAX_BUFFER_SIZE, len(entries))
        return
    # A count outlives its hash only when eviction took the hash, and would let an upload through with fewer searches
    # behind it.
    if buffer_size == 0:
        redis.delete(WRITES_KEY)
    pipeline = redis.pipeline()
    for url, entry in entries.items():
        pipeline.hsetnx(BUFFER_KEY, url, entry)
    if any(pipeline.execute()):
        redis.incr(WRITES_KEY)


def upload_staan_copies(now: datetime) -> str | None:
    """Upload every buffered copy, shuffled, as one object, returning its name.

    Returns None, leaving the copies buffered, while fewer than MIN_WRITES writes have added to them. Only the copies
    uploaded leave the buffer, so those buffered during the upload wait for the next, and a failed upload keeps them
    all.
    """
    redis = get_redis_connection("default")
    pipeline = redis.pipeline()
    pipeline.hgetall(BUFFER_KEY)
    pipeline.get(WRITES_KEY)
    buffered, writes_value = pipeline.execute()
    writes = int(writes_value or 0)
    # The buffer can be empty with writes counted only when eviction took it.
    if writes < MIN_WRITES or not buffered:
        logger.info("Waiting for more Staan copies: %d writes buffered, fewer than %d", writes, MIN_WRITES)
        return None
    entries = [json.loads(entry) for entry in buffered.values()]
    random.SystemRandom().shuffle(entries)
    documents = IndexedDocuments(documents=[IndexedDocument(**entry) for entry in entries])
    name = upload_object(documents, now, COMBINED_SEARCH_FOLDER, STAAN_RESULTS)
    pipeline = redis.pipeline()
    pipeline.hdel(BUFFER_KEY, *buffered.keys())
    pipeline.decrby(WRITES_KEY, writes)
    pipeline.execute()
    logger.info("Uploaded %d Staan copies from %d writes to %s", len(entries), writes, name)
    return name
