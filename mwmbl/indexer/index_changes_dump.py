"""Hourly change files: the index change stream (mwmbl.indexer.index_changes) flushed to B2.

A change file holds the stream's entries from its start up to the latest entry when the
flush began, as zstd-compressed JSON lines, one entry per line:

    {"id": "<stream entry id>", "page": <page index>, "doc": [<Document.as_tuple()>]}

It is uploaded to index/<index name>/changes/<first id>_<last id>.jsonl.zst, with each id
written as zero-padded "<ms>-<sequence>" so that the keys sort in time order. As with a full
dump (mwmbl.indexer.dump), a manifest is written beside it once the upload has finished, and
a change file with no manifest is an upload that did not finish.

Only once the manifest is written does the flush trim the stream, and only of the entries
it read, so an entry leaves Redis only after it is in a finished change file. A flush that
fails before then leaves the stream as it was, and the next one uploads the same entries
again, along with whatever came after. So delivery is at-least-once: change files can
overlap, and replaying them must skip ids it has already applied.

Overlapping flushes need no lock for the same reason: each trims only entries that it has
uploaded itself, so neither can drop an entry the other has yet to finish. At worst both
upload the same entries.
"""

import hashlib
import json
import tempfile
from datetime import datetime, timezone
from logging import getLogger
from typing import Optional

import redis
import zstandard

from mwmbl.indexer.dump import DUMPS_PREFIX, LICENSE, LICENSE_URL, ZSTD_LEVEL, _manifest_key
from mwmbl.indexer.index_changes import stream_key

logger = getLogger(__name__)

# Entries are a few hundred bytes, so a batch is a few MB in memory at a time.
READ_BATCH_SIZE = 10_000


def flush_index_changes(redis_client: redis.Redis, client, bucket: str, index_name: str) -> Optional[str]:
    """Upload the index's change stream as a change file and trim it, returning the file's key.

    Returns None, uploading nothing, when the stream is empty. redis_client must decode
    responses.
    """
    started = datetime.now(timezone.utc)
    key = stream_key(index_name)
    latest = redis_client.xrevrange(key, count=1)
    if not latest:
        logger.info(f"No index changes to flush for {index_name}")
        return None
    last_id = latest[0][0]

    sha256 = hashlib.sha256()
    size = 0
    count = 0
    first_id = None
    # Compressed to disk rather than memory: a stream left to reach its cap is hundreds of MB.
    with tempfile.TemporaryFile() as compressed_file:
        with zstandard.ZstdCompressor(level=ZSTD_LEVEL).stream_writer(compressed_file, closefd=False) as writer:
            for entry_id, fields in _read_entries(redis_client, key, last_id):
                first_id = first_id or entry_id
                line = {"id": entry_id, "page": int(fields["page"]), "doc": json.loads(fields["doc"])}
                encoded = (json.dumps(line) + "\n").encode("utf8")
                writer.write(encoded)
                sha256.update(encoded)
                size += len(encoded)
                count += 1
        # Another flush can trim everything up to last_id between reading it and here.
        if count == 0:
            logger.info(f"Another flush has already flushed the index changes for {index_name}")
            return None
        compressed_file.seek(0)
        object_key = f"{DUMPS_PREFIX}{index_name}/changes/{_sortable_id(first_id)}_{_sortable_id(last_id)}.jsonl.zst"
        logger.info(f"Flushing {count} index changes to {object_key}")
        client.upload_fileobj(compressed_file, bucket, object_key)

    manifest = {
        "index_name": index_name,
        "first_id": first_id,
        "last_id": last_id,
        "count": count,
        "size": size,
        "sha256": sha256.hexdigest(),
        "first_timestamp": _id_timestamp(first_id).isoformat(),
        "last_timestamp": _id_timestamp(last_id).isoformat(),
        "started": started.isoformat(),
        "finished": datetime.now(timezone.utc).isoformat(),
        "license": LICENSE,
        "license_url": LICENSE_URL,
    }
    client.put_object(Bucket=bucket, Key=_manifest_key(object_key), Body=json.dumps(manifest).encode("utf8"))

    # MINID keeps entries at or after it, so the id just past last_id drops exactly the
    # entries read and keeps any added since. Exact, not "~", which could keep some of them.
    redis_client.xtrim(key, minid=_next_id(last_id), approximate=False)
    logger.info(f"Flushed {count} index changes to {object_key}")
    return object_key


def _read_entries(redis_client: redis.Redis, key: str, last_id: str):
    start = "-"
    while batch := redis_client.xrange(key, min=start, max=last_id, count=READ_BATCH_SIZE):
        yield from batch
        start = "(" + batch[-1][0]


def _split_id(entry_id: str) -> tuple[int, int]:
    milliseconds, sequence = entry_id.split("-")
    return int(milliseconds), int(sequence)


def _sortable_id(entry_id: str) -> str:
    # 13 digits of ms last until the year 2286. A sequence number counts entries added in
    # the same ms, so ten digits is far more than one ms of indexing will ever reach.
    milliseconds, sequence = _split_id(entry_id)
    return f"{milliseconds:013d}-{sequence:010d}"


def _next_id(entry_id: str) -> str:
    milliseconds, sequence = _split_id(entry_id)
    return f"{milliseconds}-{sequence + 1}"


def _id_timestamp(entry_id: str) -> datetime:
    milliseconds, _ = _split_id(entry_id)
    return datetime.fromtimestamp(milliseconds / 1000, tz=timezone.utc)
