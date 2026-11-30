"""Combined Search's copies of Staan results, buffered and uploaded hourly (mwmbl.indexer.staan_copies)."""

import json
from datetime import datetime, timezone

import pytest
from django.core.management import call_command
from test_bucket import record_uploads

from mwmbl.crawler import bucket
from mwmbl.indexer import staan_copies
from mwmbl.indexer.index_batches import index_new_results_against_query, index_pages
from mwmbl.tinysearchengine.indexer import Document, DocumentSource, TinyIndex

NOW = datetime(2024, 5, 6, 7, 23, 0, tzinfo=timezone.utc)
NUM_PAGES = 64


def create_index(path) -> str:
    with TinyIndex.create(Document, str(path), num_pages=NUM_PAGES, page_size=4096):
        pass
    return str(path)


@pytest.fixture
def index_path(tmp_path):
    return create_index(tmp_path / "index.tinysearch")


@pytest.fixture
def uploads(monkeypatch):
    return record_uploads(monkeypatch)


def staan(title: str, url: str) -> Document:
    return Document(title, url, f"About {title}.", score=1.0, term="the query", source=DocumentSource.STAAN)


def search(index_path, query: str, count: int = 1) -> None:
    """Index Staan's results for `count` distinct searches for words of the query."""
    for i in range(count):
        documents = [staan(f"{query} {i}", f"https://{i}.example/{query.replace(' ', '-')}")]
        index_new_results_against_query(documents, query, index_path)


def buffered(redis_cache) -> list[Document]:
    return [Document(**json.loads(entry)) for entry in redis_cache.smembers(staan_copies.BUFFER_KEY)]


def all_documents(index_path) -> set[tuple]:
    with TinyIndex(Document, index_path, "r") as index:
        return {(d.term, d.url, d.title) for page in range(NUM_PAGES) for d in index.get_page(page)}


def test_each_copy_is_buffered_under_its_term_without_the_query(index_path, redis_cache):
    index_new_results_against_query([staan("Rust async runtime", "https://a.example/")], "rust async", index_path)

    documents = buffered(redis_cache)
    assert {document.term for document in documents} == {"rust", "async", "rust async"}
    assert {document.url for document in documents} == {"https://a.example/"}
    assert all(document.source == DocumentSource.STAAN_INDEXED for document in documents)
    assert all(document.last_crawled is None and document.user_ids is None for document in documents)
    assert redis_cache.get(staan_copies.WRITES_KEY) == b"1"


def test_a_repeated_search_adds_nothing_and_does_not_count_as_a_write(index_path, redis_cache):
    search(index_path, "zebra")
    search(index_path, "zebra")

    assert redis_cache.scard(staan_copies.BUFFER_KEY) == 1
    assert redis_cache.get(staan_copies.WRITES_KEY) == b"1"


def test_a_redis_failure_does_not_fail_the_write(index_path, settings):
    settings.CACHES = {
        "default": {
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": "redis://127.0.0.1:1/0",
            "OPTIONS": {"CLIENT_CLASS": "django_redis.client.DefaultClient"},
        }
    }

    assert index_new_results_against_query([staan("Zebra", "https://z.example/")], "zebra", index_path) == {
        "https://z.example/"
    }
    assert ("zebra", "https://z.example/", "Zebra") in all_documents(index_path)


def test_a_full_buffer_drops_new_copies(index_path, redis_cache, monkeypatch):
    monkeypatch.setattr(staan_copies, "MAX_BUFFER_SIZE", 1)
    search(index_path, "zebra", count=2)

    assert redis_cache.scard(staan_copies.BUFFER_KEY) == 1


def test_the_upload_is_one_shuffled_object_of_every_copy_that_empties_the_buffer(index_path, redis_cache, uploads):
    search(index_path, "zebra crossing", count=staan_copies.MIN_WRITES)
    copies = set(redis_cache.smembers(staan_copies.BUFFER_KEY))

    call_command("upload_staan_copies")

    ((name, uploaded),) = uploads
    assert "/staan-results/combined-search/" in name
    uploaded_copies = [Document(**document) for document in uploaded["documents"]]
    assert {staan_copies._entry(document).encode() for document in uploaded_copies} == copies
    assert len(uploaded_copies) == len(copies) == 3 * staan_copies.MIN_WRITES
    assert not redis_cache.keys("staan-copies:*")


def test_the_upload_is_shuffled(index_path, redis_cache, uploads, monkeypatch):
    search(index_path, "zebra", count=staan_copies.MIN_WRITES)
    shuffled = []
    monkeypatch.setattr(staan_copies.random.SystemRandom, "shuffle", lambda self, entries: shuffled.append(entries))

    staan_copies.upload_staan_copies(NOW)

    ((_, uploaded),) = uploads
    assert shuffled and [d["url"] for d in shuffled[0]] == [d["url"] for d in uploaded["documents"]]


def test_replaying_the_upload_restores_the_copies(index_path, redis_cache, uploads, tmp_path):
    search(index_path, "zebra crossing", count=staan_copies.MIN_WRITES)
    staan_copies.upload_staan_copies(NOW)
    restored_path = create_index(tmp_path / "restored.tinysearch")

    ((_, uploaded),) = uploads
    with TinyIndex(Document, restored_path, "r") as indexer:
        documents = [Document(**document) for document in uploaded["documents"]]
        page_documents = {}
        for document in documents:
            page_documents.setdefault(indexer.get_key_page_index(document.term), []).append(document)
    index_pages(restored_path, page_documents)

    assert all_documents(restored_path) == all_documents(index_path)


def test_too_few_writes_wait_for_the_next_hour(index_path, redis_cache, uploads):
    search(index_path, "zebra", count=staan_copies.MIN_WRITES - 1)

    assert staan_copies.upload_staan_copies(NOW) is None
    assert uploads == []

    search(index_path, "okapi")
    staan_copies.upload_staan_copies(NOW)

    ((_, uploaded),) = uploads
    assert len(uploaded["documents"]) == staan_copies.MIN_WRITES


def test_copies_buffered_during_the_upload_are_kept_for_the_next(index_path, redis_cache, uploads, monkeypatch):
    search(index_path, "zebra", count=staan_copies.MIN_WRITES)
    record = bucket.upload

    def upload_while_searching(data, name):
        search(index_path, "okapi")
        record(data, name)

    monkeypatch.setattr(bucket, "upload", upload_while_searching)
    staan_copies.upload_staan_copies(NOW)

    assert [document.term for document in buffered(redis_cache)] == ["okapi"]
    assert redis_cache.get(staan_copies.WRITES_KEY) == b"1"


def test_a_failed_upload_keeps_the_copies_for_the_next(index_path, redis_cache, uploads, monkeypatch):
    search(index_path, "zebra", count=staan_copies.MIN_WRITES)
    record = bucket.upload

    def failing_upload(data, name):
        raise ConnectionError("The bucket went away")

    monkeypatch.setattr(bucket, "upload", failing_upload)
    with pytest.raises(ConnectionError):
        staan_copies.upload_staan_copies(NOW)

    search(index_path, "okapi")
    monkeypatch.setattr(bucket, "upload", record)
    staan_copies.upload_staan_copies(NOW)

    ((_, uploaded),) = uploads
    assert len(uploaded["documents"]) == staan_copies.MIN_WRITES + 1


def test_a_search_repeated_while_its_copies_wait_does_not_count_as_a_write(index_path, redis_cache, uploads):
    search(index_path, "zebra")
    staan_copies.upload_staan_copies(NOW)
    search(index_path, "zebra")

    assert redis_cache.scard(staan_copies.BUFFER_KEY) == 0
    assert redis_cache.get(staan_copies.WRITES_KEY) is None


def test_copies_waiting_for_an_upload_count_towards_the_cap(index_path, redis_cache, uploads, monkeypatch):
    search(index_path, "zebra")
    staan_copies.upload_staan_copies(NOW)
    monkeypatch.setattr(staan_copies, "MAX_BUFFER_SIZE", 1)
    search(index_path, "okapi")

    assert redis_cache.scard(staan_copies.BUFFER_KEY) == 0
