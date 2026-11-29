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

from mwmbl.settings import VERSION
from mwmbl.storage_drivers import upload
from mwmbl.tinysearchengine.indexer import Document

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
