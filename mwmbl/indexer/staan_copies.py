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
# How many index writes added to the buffer, so that the upload can wait for enough of them.
WRITES_KEY = "staan-copies:writes"
# What an upload takes from the buffer, kept until it has succeeded. An upload that fails, or that waits for more
# writes, leaves them for the next, which adds the buffer to them.
UPLOADING_KEY = "staan-copies:uploading"
UPLOADING_WRITES_KEY = "staan-copies:uploading-writes"

MAX_BUFFER_SIZE = 100_000
# Fewer writes than this in an hour, and the object would come close to telling which pages each search returned.
MIN_WRITES = 10

STAAN_RESULTS = "staan-results"
COMBINED_SEARCH_FOLDER = "combined-search"

# A write that adds nothing new, only URLs already waiting in either hash, does not count towards MIN_WRITES: one
# query searched again and again would otherwise upload only that query's pages. The cap counts both hashes, since
# copies an upload waits for, or failed to upload, stay in the second. A count outlives its hash only when eviction
# took the hash, and would let an upload through with fewer searches behind it, so it goes when its hash is new.
# ARGV holds the cap, then each URL and its entry.
_BUFFER_SCRIPT = """
if redis.call('HLEN', KEYS[1]) + redis.call('HLEN', KEYS[3]) >= tonumber(ARGV[1]) then
    return -1
end
if redis.call('EXISTS', KEYS[1]) == 0 then
    redis.call('DEL', KEYS[2])
end
local added = 0
for i = 2, #ARGV, 2 do
    if redis.call('HEXISTS', KEYS[3], ARGV[i]) == 0 then
        added = added + redis.call('HSETNX', KEYS[1], ARGV[i], ARGV[i + 1])
    end
end
if added > 0 then
    redis.call('INCR', KEYS[2])
end
return added
"""

# One script, so that a copy buffered while it runs is either moved or left for the next upload, never lost. After a
# successful upload there is nothing waiting, and the buffer is renamed rather than copied, which would hold up Redis.
_TAKE_SCRIPT = """
if redis.call('EXISTS', KEYS[3]) == 0 then
    redis.call('DEL', KEYS[4])
    if redis.call('EXISTS', KEYS[1]) == 1 then
        redis.call('RENAME', KEYS[1], KEYS[3])
    end
else
    local buffered = redis.call('HGETALL', KEYS[1])
    for i = 1, #buffered, 2 do
        redis.call('HSET', KEYS[3], buffered[i], buffered[i + 1])
    end
end
local writes = redis.call('INCRBY', KEYS[4], tonumber(redis.call('GET', KEYS[2]) or '0'))
redis.call('DEL', KEYS[1], KEYS[2])
return writes
"""


def _entry(document: Document) -> str:
    return json.dumps(dataclasses.asdict(document), sort_keys=True)


def buffer_staan_copies(documents: Iterable[Document]) -> None:
    """Buffer the documents an index write stored, one entry per URL. Never raises."""
    entries = {document.url: _entry(document) for document in documents}
    if not entries:
        return
    arguments = [argument for url_entry in entries.items() for argument in url_entry]
    try:
        added = get_redis_connection("default").eval(
            _BUFFER_SCRIPT, 3, BUFFER_KEY, WRITES_KEY, UPLOADING_KEY, MAX_BUFFER_SIZE, *arguments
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
    entries = [json.loads(entry) for entry in redis.hvals(UPLOADING_KEY)]
    random.SystemRandom().shuffle(entries)
    documents = IndexedDocuments(documents=[IndexedDocument(**entry) for entry in entries])
    name = upload_object(documents, now, COMBINED_SEARCH_FOLDER, STAAN_RESULTS)
    redis.delete(UPLOADING_KEY, UPLOADING_WRITES_KEY)
    logger.info("Uploaded %d Staan copies from %d writes to %s", len(entries), writes, name)
    return name
