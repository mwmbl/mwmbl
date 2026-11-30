"""Combined Search's copies of Staan results, buffered in Redis and uploaded to the crawl bucket once an hour.

index_new_results_against_query files each Staan result under every unigram and bigram of the user's query that it
matches. An object per search would put the terms of one query in the world-readable bucket, with the second it was
searched. So each copy, one document under one term, goes into a Redis set on its own, and upload_staan_copies takes
the whole set once an hour and uploads it shuffled, as one object, whose time is the upload's. No entry carries the
query, the user or the time of the search, and the set keeps one entry for a copy written by many searches, so the
object does not say how often anything was searched either.

Buffering must never affect a search, as with mwmbl.indexer.purge_queue: a Redis failure is logged and swallowed, and
MAX_BUFFER_SIZE bounds the set. Losing entries, to a failure or to production Redis's allkeys-lru eviction, is
harmless: the copies are in the index, and are written again by the next search for the query.

Each entry is an IndexedDocument, the document exactly as it was handed to index_pages, with its term set. A replay
stores it under its term again: index_pages(index_path, {indexer.get_key_page_index(document.term): [document]}).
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
# How many index writes added to the buffer, so that the upload can wait for enough of them.
WRITES_KEY = "staan-copies:writes"
# What an upload takes from the buffer, kept until it has succeeded. An upload that fails, or that waits for more
# writes, leaves them for the next, which adds the buffer to them.
UPLOADING_KEY = "staan-copies:uploading"
UPLOADING_WRITES_KEY = "staan-copies:uploading-writes"

MAX_BUFFER_SIZE = 100_000
# Fewer writes than this in an hour, and the object would come close to telling what each of them searched for.
MIN_WRITES = 10

STAAN_RESULTS = "staan-results"
COMBINED_SEARCH_FOLDER = "combined-search"

# A write that adds nothing new, a repeat of copies already waiting in either set, does not count towards MIN_WRITES:
# one query searched again and again would otherwise upload only that query's copies. The cap counts both sets, since
# copies an upload waits for, or failed to upload, stay in the second.
_BUFFER_SCRIPT = """
if redis.call('SCARD', KEYS[1]) + redis.call('SCARD', KEYS[3]) >= tonumber(ARGV[1]) then
    return -1
end
local added = 0
for i = 2, #ARGV do
    if redis.call('SISMEMBER', KEYS[3], ARGV[i]) == 0 then
        added = added + redis.call('SADD', KEYS[1], ARGV[i])
    end
end
if added > 0 then
    redis.call('INCR', KEYS[2])
end
return added
"""

# One script, so that a copy buffered while it runs is either moved or left for the next upload, never lost.
_TAKE_SCRIPT = """
redis.call('SUNIONSTORE', KEYS[3], KEYS[3], KEYS[1])
local writes = redis.call('INCRBY', KEYS[4], tonumber(redis.call('GET', KEYS[2]) or '0'))
redis.call('DEL', KEYS[1], KEYS[2])
return writes
"""


def _entry(document: Document) -> str:
    return json.dumps(dataclasses.asdict(document), sort_keys=True)


def buffer_staan_copies(documents: Iterable[Document]) -> None:
    """Buffer the copies an index write stored, each a document with its term. Never raises."""
    entries = list(dict.fromkeys(_entry(document) for document in documents))
    if not entries:
        return
    try:
        added = get_redis_connection("default").eval(
            _BUFFER_SCRIPT, 3, BUFFER_KEY, WRITES_KEY, UPLOADING_KEY, MAX_BUFFER_SIZE, *entries
        )
    except Exception:
        logger.warning("Could not buffer %d Staan copies for the crawl bucket", len(entries), exc_info=True)
        return
    if added == -1:
        logger.warning("The Staan copy buffer is full (%d); dropping %d copies", MAX_BUFFER_SIZE, len(entries))


def upload_staan_copies(now: datetime) -> str | None:
    """Upload every buffered copy, shuffled, as one object, returning its name.

    Returns None, leaving the copies buffered, while fewer than MIN_WRITES writes have added to them.
    """
    redis = get_redis_connection("default")
    writes = redis.eval(_TAKE_SCRIPT, 4, BUFFER_KEY, WRITES_KEY, UPLOADING_KEY, UPLOADING_WRITES_KEY)
    if writes < MIN_WRITES:
        logger.info("Waiting for more Staan copies: %d writes buffered, fewer than %d", writes, MIN_WRITES)
        return None
    entries = [json.loads(entry) for entry in redis.smembers(UPLOADING_KEY)]
    random.SystemRandom().shuffle(entries)
    documents = IndexedDocuments(documents=[IndexedDocument(**entry) for entry in entries])
    name = upload_object(documents, now, COMBINED_SEARCH_FOLDER, STAAN_RESULTS)
    redis.delete(UPLOADING_KEY, UPLOADING_WRITES_KEY)
    logger.info("Uploaded %d Staan copies from %d writes to %s", len(entries), writes, name)
    return name
