"""Replaying change files (mwmbl.indexer.index_changes_dump) onto an index restored from a dump.

A full dump takes hours, and a page written while it runs may or may not be in it, so a
restore replays every change file that ends at or after the dump started. Replaying a
document that is already on its page changes nothing, so that overlap is harmless, as is the
overlap between change files themselves, whose ids are skipped once applied.

Each recorded document is what a write stored, so it replaces the page's document with the
same URL rather than being merged into it the way a crawled document is: its user_ids and
crawl time are already the merged ones. By URL whatever the term, because indexing and
curation keep one document per URL on a page, so a write that stored a URL under a new
term dropped its copy under the old one. The page is then put back in the order
indexing would give it (index_batches.sort_documents): curated documents first, then
widgets, then each term's documents ranked by the HeuristicRanker and interleaved term by
term. So a page that has filled up since the dump drops the same kind of document indexing
would have dropped - the lowest-ranked of its most crowded terms.

Removals are not recorded (see mwmbl.indexer.index_changes), so a replay can bring back a
document purged, reverted or pushed off its page since the dump, until the next full one.

The replay is for a freshly restored index that nothing else is writing to - possibly at
the search index's own path, with the server stopped. Onto the live index it would put
flushed versions of documents back over newer writes still in the stream.
"""

import hashlib
import json
import tempfile
from collections import deque
from datetime import datetime, timedelta
from itertools import groupby
from logging import getLogger
from pathlib import Path
from typing import Iterable, Iterator

import zstandard

from mwmbl.indexer.dump import DUMPS_PREFIX, _manifest_key
from mwmbl.indexer.index_batches import sort_documents
from mwmbl.indexer.index_changes_dump import _split_id
from mwmbl.tinysearchengine.indexer import CURATED_STATES, Document, PageError, TinyIndex
from mwmbl.tinysearchengine.rank import HeuristicRanker

logger = getLogger(__name__)

# A dump's `started` is the dumping host's clock and change file ids are Redis's, so the
# replay starts a little earlier than the dump to cover drift between the two. Overlap is
# harmless.
CLOCK_MARGIN = timedelta(minutes=10)


def replay_changes_since_dump(client, bucket: str, dump_key: str, index_path: Path) -> int:
    """Replay the changes recorded since this full dump started onto the index restored from it."""
    manifest = json.loads(client.get_object(Bucket=bucket, Key=_manifest_key(dump_key))["Body"].read())
    since = datetime.fromisoformat(manifest["started"]) - CLOCK_MARGIN
    return replay_index_changes(client, bucket, manifest["index_name"], index_path, since)


def replay_index_changes(client, bucket: str, index_name: str, index_path: Path, since: datetime) -> int:
    """Apply the index's change files that end at or after `since` to the index, oldest first.

    Returns the number of entries applied. Raises if a change file does not match its manifest.
    """
    applied_up_to = (-1, -1)
    num_applied = 0
    # Unheard, because the index may be the search index itself, and its writes recorded again.
    with TinyIndex(Document, index_path, "w", notify_store_listeners=False) as index:
        ranker = HeuristicRanker(index, None, score_threshold=float("-inf"))
        for key, manifest in _change_files(client, bucket, index_name, since):
            with tempfile.TemporaryFile() as lines_file:
                _download_checked(client, bucket, key, manifest, lines_file)
                lines_file.seek(0)
                # Streamed rather than loaded: a file can hold up to the stream's cap of entries.
                entries = (json.loads(line) for line in lines_file)
                num_file_applied = _apply(index, ranker, _entries_after(entries, applied_up_to))
                # Ids only rise within a file, and files are in order of their first id. The
                # last line rather than the manifest's last_id: a flush that another one
                # trimmed under it uploads fewer entries than its last_id says.
                lines_file.seek(0)
                last_line = deque(lines_file, maxlen=1)[0]
                applied_up_to = max(applied_up_to, _split_id(json.loads(last_line)["id"]))
            logger.info(f"Replayed {num_file_applied} of {manifest['count']} index changes from {key}")
            num_applied += num_file_applied
    return num_applied


def _entries_after(entries: Iterable[dict], applied_up_to: tuple[int, int]) -> Iterator[dict]:
    # An overlapping file repeats entries an earlier one applied; compared as numbers, as
    # the raw ids do not sort as strings.
    return (entry for entry in entries if _split_id(entry["id"]) > applied_up_to)


def _change_files(client, bucket: str, index_name: str, since: datetime) -> Iterable[tuple[str, dict]]:
    """The finished change files ending at or after `since`, with their manifests, in key order."""
    paginator = client.get_paginator("list_objects_v2")
    keys = {
        listed["Key"]
        for page in paginator.paginate(Bucket=bucket, Prefix=f"{DUMPS_PREFIX}{index_name}/changes/")
        for listed in page.get("Contents", [])
    }
    # A change file with no manifest is an upload that did not finish; its entries are in a
    # later file, because the stream is trimmed only once a manifest is written.
    finished_keys = sorted(key for key in keys if key.endswith(".jsonl.zst") and _manifest_key(key) in keys)
    # The key ends in the file's last id, so most old files are passed over without
    # fetching their manifests, of which there is one an hour forever.
    since_ms = int(since.timestamp() * 1000)
    recent_keys = [key for key in finished_keys if _last_milliseconds(key) >= since_ms]
    for key in recent_keys:
        manifest = json.loads(client.get_object(Bucket=bucket, Key=_manifest_key(key))["Body"].read())
        if datetime.fromisoformat(manifest["last_timestamp"]) >= since:
            yield key, manifest


def _last_milliseconds(key: str) -> int:
    last_id = key.rsplit("/", 1)[1].removesuffix(".jsonl.zst").split("_")[1]
    milliseconds, _ = _split_id(last_id)
    return milliseconds


def _download_checked(client, bucket: str, key: str, manifest: dict, lines_file):
    """Decompress the change file into lines_file, raising unless it matches its manifest."""
    sha256 = hashlib.sha256()
    size = 0
    body = client.get_object(Bucket=bucket, Key=key)["Body"]
    with zstandard.ZstdDecompressor().stream_reader(body) as decompressed:
        while chunk := decompressed.read(1024 * 1024):
            sha256.update(chunk)
            size += len(chunk)
            lines_file.write(chunk)
    if size != manifest["size"] or sha256.hexdigest() != manifest["sha256"]:
        raise ValueError(
            f"{key} does not match its manifest: {size} bytes with SHA-256 {sha256.hexdigest()}, "
            f"expected {manifest['size']} bytes with {manifest['sha256']}"
        )


def _apply(index: TinyIndex, ranker: HeuristicRanker, entries: Iterable[dict]) -> int:
    # Each write records one run of entries for its page, so consecutive entries are grouped
    # to read and store each page once per write rather than once per document.
    num_applied = 0
    for page_index, page_entries in groupby(entries, key=lambda entry: entry["page"]):
        # Later entries for the same URL are newer writes of it, so they win.
        incoming = {}
        num_entries = 0
        for entry in page_entries:
            document = Document(*entry["doc"])
            incoming.pop(document.url, None)
            incoming[document.url] = document
            num_entries += 1
        try:
            with index.page(page_index) as page:
                kept = [doc for doc in page.documents if doc.url not in incoming]
                page.store(_ordered(kept, list(incoming.values()), ranker))
            num_applied += num_entries
        except PageError:
            logger.exception("Skipping index page %d", page_index)
    return num_applied


def _ordered(kept: list[Document], incoming: list[Document], ranker: HeuristicRanker) -> list[Document]:
    # sort_documents ranks only the incoming documents that have a term and are not curated,
    # and takes curated ones from the existing documents, so the rest of the incoming go
    # with those - the curated ones first, as the newest curation.
    unranked = []
    ranked = []
    for doc in incoming:
        is_unranked = doc.term is None or doc.state in CURATED_STATES
        (unranked if is_unranked else ranked).append(doc)
    return sort_documents(ranked, unranked + kept, ranker)
