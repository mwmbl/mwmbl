"""The crawl bucket's copies of the server's own index writes (mwmbl.crawler.bucket)."""

import gzip
import json
import re
from datetime import datetime, timezone

from mwmbl.crawler import bucket
from mwmbl.settings import VERSION
from mwmbl.tinysearchengine.indexer import Document, DocumentSource, DocumentState

NOW = datetime(2024, 5, 6, 7, 8, 9, tzinfo=timezone.utc)


def record_uploads(monkeypatch) -> list[tuple[str, dict]]:
    """Stand in for the bucket, returning the (name, object) of each upload."""
    uploads = []

    def upload(data: bytes, name: str) -> None:
        uploads.append((name, json.loads(gzip.decompress(data))))

    monkeypatch.setattr(bucket, "upload", upload)
    return uploads


def test_an_upload_is_filed_by_date_type_and_folder_in_time_order(monkeypatch):
    uploads = record_uploads(monkeypatch)

    filename = bucket.upload_indexed_documents([], NOW, "folder", bucket.SEED_RESULTS)

    assert [name for name, _ in uploads] == [filename]
    seconds_into_the_day = 7 * 3600 + 8 * 60 + 9
    assert re.fullmatch(
        rf"1/{VERSION}/2024-05-06/seed-results/folder/{seconds_into_the_day:05d}__[0-9a-f]{{8}}\.json\.gz", filename
    )


def test_the_uploaded_documents_make_the_same_documents_again(monkeypatch):
    uploads = record_uploads(monkeypatch)
    documents = [
        Document("Tokio", "https://tokio.rs/", "Async.", user_ids=[3], last_crawled=1_700_000_000),
        Document(
            "Red panda",
            "https://commons.wikimedia.org/wiki/File:Red_panda.jpg",
            "A red panda.",
            score=1.5,
            term="panda",
            state=DocumentState.FROM_USER,
            source=DocumentSource.COMMONS_CC_BY_SA_4_0,
        ),
    ]

    bucket.upload_indexed_documents(documents, NOW, "folder", bucket.IMAGE_RESULTS)

    ((_, uploaded),) = uploads
    assert [Document(**document) for document in uploaded["documents"]] == documents
