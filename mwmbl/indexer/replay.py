"""Replay the index writes the crawl bucket holds since a full dump (see mwmbl.indexer.dump).

Crawler submissions (`results/<username>`), seed crawl rounds, Commons images and Combined
Search's Staan copies are uploaded to the crawl bucket after they are indexed. Indexing them
again in time order brings a restored dump up to date; curation and widgets are not uploaded. They go back through
index_documents, so the blacklist as it is now drops what has since been blacklisted.

Only for a freshly restored index that nothing else writes to: a live index would take
documents again out of order, and a concurrent writer could race the replay.
"""

import gzip
import re
from datetime import datetime, timedelta, timezone
from logging import getLogger
from typing import NamedTuple, Optional

from mwmbl.crawler.bucket import (
    CRAWLER_RESULTS,
    IMAGE_RESULTS,
    SEED_RESULTS,
    IndexedDocuments,
    SubmittedResults,
    submitted_documents,
)
from mwmbl.imagesearch.indexing import COMMONS_FOLDER
from mwmbl.indexer.dump import read_manifest
from mwmbl.indexer.index_batches import index_documents
from mwmbl.indexer.index_client import serving
from mwmbl.indexer.staan_copies import COMBINED_SEARCH_FOLDER, STAAN_RESULTS
from mwmbl.models import SEED_CRAWLER_USERNAME, MwmblUser
from mwmbl.settings import VERSION
from mwmbl.storage_drivers import download, get_batches_for_prefix
from mwmbl.tinysearchengine.indexer import Document
from mwmbl.utils import utc_today

logger = getLogger(__name__)

# How long before a dump started to replay from. A crawler submission is uploaded seconds
# after it is indexed, but Staan copies are uploaded hourly, timestamped with the upload
# rather than the write, and an upload that waits for enough searches or fails is retried
# the next hour. The dump also reads its pages over hours, so a write made after it started
# may or may not be in it. Replaying a document the dump already holds is harmless, since
# the index keeps one copy of each URL on a page, so the margin is generous.
REPLAY_MARGIN = timedelta(hours=6)

# The server's own writes, each taken only from the one folder the server files it under.
# Crawlers can write only under results/<their username>, so nothing a crawler submits is
# ever read as one of these.
SERVER_FOLDERS = {
    SEED_RESULTS: SEED_CRAWLER_USERNAME,
    IMAGE_RESULTS: COMMONS_FOLDER,
    STAAN_RESULTS: COMBINED_SEARCH_FOLDER,
}

# index_documents writes each page once per call, so indexing several objects together
# saves reading and writing the pages they share once per object. Batches keep the time
# order between them. Within one, copies of a URL compete by rank, as they would have on
# their page; a batch goes in newest first, so a tie keeps the newer copy, as it did live.
BATCH_DOCUMENTS = 1000

# Only the current VERSION is listed: dumps are monthly, and VERSION has never changed.
KEY_PATTERN = re.compile(
    rf"1/{re.escape(VERSION)}/(?P<date>\d{{4}}-\d{{2}}-\d{{2}})/(?P<object_type>[^/]+)/(?P<folder>[^/]+)/"
    r"(?P<seconds>\d{5})__[0-9a-f]{8}\.json\.gz"
)


class ReplayFailed(Exception):
    pass


class BucketObject(NamedTuple):
    time: datetime
    object_type: str
    folder: str
    key: str


def parse_key(key: str) -> BucketObject:
    match = KEY_PATTERN.fullmatch(key)
    if match is None:
        raise ValueError(f"{key} is not named as the server names uploads")
    day = datetime.fromisoformat(match["date"]).replace(tzinfo=timezone.utc)
    time = day + timedelta(seconds=int(match["seconds"]))
    return BucketObject(time, match["object_type"], match["folder"], key)


def list_objects(since: datetime) -> list[BucketObject]:
    """The objects of every replayed type from `since` on, oldest first."""
    objects = []
    day = since.astimezone(timezone.utc).date()
    while day <= utc_today():
        prefixes = [f"1/{VERSION}/{day}/{CRAWLER_RESULTS}/"]
        prefixes += [f"1/{VERSION}/{day}/{object_type}/{folder}/" for object_type, folder in SERVER_FOLDERS.items()]
        for prefix in prefixes:
            for key in get_batches_for_prefix(prefix):
                bucket_object = parse_key(key)
                if bucket_object.time >= since:
                    objects.append(bucket_object)
        day += timedelta(days=1)
    return sorted(objects, key=lambda bucket_object: (bucket_object.time, bucket_object.key))


class _UserIds:
    """Each crawler's user id. An object uploaded before ids were stored in it has only its
    folder, the username at the time. A user since renamed or deleted is not found, and one
    who joined after the upload took the name over, so their documents go unattributed."""

    def __init__(self):
        self._by_username: dict[str, Optional[MwmblUser]] = {}

    def get(self, submitted: SubmittedResults, bucket_object: BucketObject) -> Optional[int]:
        if submitted.user_id is not None:
            return submitted.user_id
        if bucket_object.folder not in self._by_username:
            user = MwmblUser.objects.filter(username=bucket_object.folder).first()
            logger.warning(f"Attributing {bucket_object.folder}'s results without user ids to {user}")
            self._by_username[bucket_object.folder] = user
        user = self._by_username[bucket_object.folder]
        return None if user is None or user.date_joined > bucket_object.time else user.id


def object_documents(bucket_object: BucketObject, data: bytes, user_ids: _UserIds) -> list[Document]:
    body = gzip.decompress(data)
    if bucket_object.object_type == CRAWLER_RESULTS:
        submitted = SubmittedResults.model_validate_json(body)
        user_id = user_ids.get(submitted, bucket_object)
        return submitted_documents(submitted, user_id, int(bucket_object.time.timestamp()))
    indexed = IndexedDocuments.model_validate_json(body)
    return [Document(**document.model_dump()) for document in indexed.documents]


def replay_index_changes(index_path: str, since: datetime) -> int:
    """Index every object uploaded from `since` on, returning how many were replayed."""
    objects = list_objects(since)
    logger.info(f"Replaying {len(objects)} objects uploaded since {since.isoformat()} into {index_path}")
    user_ids = _UserIds()
    batch: list[Document] = []
    # Everything uploaded before it is in the index. Replaying an object twice is harmless.
    resume_from = since
    # Its own server, since nothing else may write the restored index while this runs.
    with serving(index_path):
        for number, bucket_object in enumerate(objects, start=1):
            try:
                batch += object_documents(bucket_object, download(bucket_object.key), user_ids)
                if len(batch) >= BATCH_DOCUMENTS or number == len(objects):
                    index_documents(batch[::-1], index_path)
                    logger.info(f"Replayed {number} of {len(objects)} objects, up to {bucket_object.time.isoformat()}")
                    batch = []
                    resume_from = bucket_object.time
            except Exception as error:
                raise ReplayFailed(
                    f"Replaying {bucket_object.key}, uploaded {bucket_object.time.isoformat()}, failed. "
                    f"Resume with --since {resume_from.isoformat()}, or skip it with a --since after it"
                ) from error
        return len(objects)


def replay_since_dump(index_path: str, client, bucket: str, dump_key: str) -> int:
    """Replay from a little before the dump started; see REPLAY_MARGIN."""
    started = datetime.fromisoformat(read_manifest(client, bucket, dump_key)["started"])
    return replay_index_changes(index_path, started - REPLAY_MARGIN)


def parse_since(value: str) -> datetime:
    since = datetime.fromisoformat(value)
    if since.tzinfo is None:
        raise ValueError(f"{value} has no time zone; give one, e.g. {value}+00:00")
    return since
