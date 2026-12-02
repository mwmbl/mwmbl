"""Objects uploaded to the crawl bucket, under `1/{VERSION}/{date}/{object_type}/{folder}/`.

The bucket is world-readable, so nothing private goes in it. Besides what crawlers submit, it
holds a copy of every write the server makes to the index itself, so that the index can be
rebuilt from the last full dump by replaying the bucket's objects in time order.
"""

import dataclasses
import gzip
from datetime import datetime, timezone
from typing import Optional
from uuid import uuid4

from ninja import Schema

from mwmbl.crawler.batch import Results
from mwmbl.settings import NUM_EXTRACT_CHARS, NUM_TITLE_CHARS, VERSION
from mwmbl.storage_drivers import upload
from mwmbl.tinysearchengine.indexer import Document

# POST /crawler/results submissions, each a SubmittedResults filed under its crawler's username.
CRAWLER_RESULTS = "results"
# The object types of the server's own index writes. Each object is an IndexedDocuments.
SEED_RESULTS = "seed-results"
IMAGE_RESULTS = "image-results"


class IndexedDocument(Schema):
    """A Document, field for field, as it was handed to the index."""

    title: str
    url: str
    extract: str
    score: Optional[float] = None
    term: Optional[str] = None
    state: Optional[int] = None
    user_ids: Optional[list[int]] = None
    last_crawled: Optional[int] = None
    source: Optional[int] = None


class IndexedDocuments(Schema):
    documents: list[IndexedDocument]


class SubmittedResults(Results):
    """A POST /crawler/results submission as uploaded: without its api_key, which the bucket
    would publish, and with its submitter's id. The folder is the username at the time, and
    a username can change or pass to another user, so a replay needs the id. It is no secret:
    the index stores it in the documents' user_ids."""

    user_id: Optional[int] = None


class FutureLastCrawled(ValueError):
    def __init__(self, url: str):
        super().__init__(f"last_crawled timestamp is in the future for URL: {url}")


def _truncated(text: str, limit: int) -> str:
    """The text cut to the limit the crawler cuts it to, so a client that does not cannot
    store more: a result is shown at that length, and its text is copied to every page of
    its terms and kept for comparison with other crawlers' copies."""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def submitted_documents(results: Results, user_id: Optional[int], submitted: int) -> list[Document]:
    """The documents POST /crawler/results indexes for a submission made at `submitted`, a Unix
    timestamp. Raises FutureLastCrawled for a result crawled after it was submitted."""
    documents = []
    for result in results.results:
        if result.last_crawled is not None and result.last_crawled > submitted:
            raise FutureLastCrawled(result.url)
        last_crawled = result.last_crawled if result.last_crawled is not None else submitted
        documents.append(
            Document(
                url=result.url,
                title=_truncated(result.title, NUM_TITLE_CHARS),
                extract=_truncated(result.extract, NUM_EXTRACT_CHARS),
                user_ids=None if user_id is None else [user_id],
                last_crawled=last_crawled,
            )
        )
    return documents


def upload_object(model_object: Schema, now: datetime, folder: str, object_type: str) -> str:
    seconds = (now - datetime(now.year, now.month, now.day, tzinfo=timezone.utc)).seconds

    # How to pad a string with zeros: https://stackoverflow.com/a/39402910
    # Maximum seconds in a day is 60*60*24 = 86400, so 5 digits is enough
    padded_seconds = str(seconds).zfill(5)

    # See discussion here: https://stackoverflow.com/a/13484764
    uid = str(uuid4())[:8]

    filename = f"1/{VERSION}/{now.date()}/{object_type}/{folder}/{padded_seconds}__{uid}.json.gz"
    data = gzip.compress(model_object.json().encode("utf8"))
    upload(data, filename)
    return filename


def upload_indexed_documents(documents: list[Document], now: datetime, folder: str, object_type: str) -> str:
    """Upload the documents an index write was handed, so that it can be replayed through the same function."""
    indexed = IndexedDocuments(documents=[IndexedDocument(**dataclasses.asdict(document)) for document in documents])
    return upload_object(indexed, now, folder, object_type)
