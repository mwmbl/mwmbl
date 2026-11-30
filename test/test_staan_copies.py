"""Combined Search's copies of Staan results, buffered and uploaded hourly (mwmbl.indexer.staan_copies)."""

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from django.core.management import call_command
from test_bucket import record_uploads

import mwmbl.tinysearchengine.combined_search as combined_search
from mwmbl.crawler import bucket
from mwmbl.indexer import index_batches, staan_copies
from mwmbl.indexer.index_batches import index_documents
from mwmbl.tinysearchengine.indexer import Document, DocumentSource, TinyIndex

NOW = datetime(2024, 5, 6, 7, 23, 0, tzinfo=timezone.utc)
NUM_PAGES = 1024


def create_index(path) -> str:
    with TinyIndex.create(Document, str(path), num_pages=NUM_PAGES, page_size=4096):
        pass
    return str(path)


@pytest.fixture
def index_path(tmp_path, monkeypatch):
    path = create_index(tmp_path / "index.tinysearch")
    monkeypatch.setattr(combined_search, "index_path", Path(path))
    monkeypatch.setattr(index_batches, "filter_blacklisted_documents", lambda documents: documents)
    return path


@pytest.fixture
def uploads(monkeypatch):
    return record_uploads(monkeypatch)


def staan(title: str, url: str, extract: str | None = None) -> Document:
    return Document(title, url, extract or f"About {title}.", score=6.0, source=DocumentSource.STAAN)


def search(query: str, count: int = 1) -> None:
    """Index Staan's results for `count` distinct searches."""
    for i in range(count):
        combined_search.index_staan_results([staan(f"{query} {i}", f"https://{i}.example/{query.replace(' ', '-')}")])


def buffered(redis_cache) -> list[Document]:
    return [Document(**json.loads(entry)) for entry in redis_cache.hvals(staan_copies.BUFFER_KEY)]


def all_documents(index_path) -> set[tuple]:
    with TinyIndex(Document, index_path, "r") as index:
        return {(d.term, d.url, d.title, d.source) for page in range(NUM_PAGES) for d in index.get_page(page)}


def documents_by_page(index_path) -> set[tuple]:
    """Each page's documents, without the term: when two of a document's terms share a page, the page keeps one copy
    of its URL, and which term that copy has depends on the order the documents were indexed in."""
    with TinyIndex(Document, index_path, "r") as index:
        return {(page, d.url, d.title, d.source) for page in range(NUM_PAGES) for d in index.get_page(page)}


def test_each_stored_document_is_buffered_once_without_term_or_rank(index_path, redis_cache):
    combined_search.index_staan_results([staan("Rust async runtime", "https://a.example/")])

    assert buffered(redis_cache) == [
        Document(
            "Rust async runtime", "https://a.example/", "About Rust async runtime.", source=DocumentSource.STAAN_INDEXED
        )
    ]
    assert redis_cache.get(staan_copies.WRITES_KEY) == b"1"


def test_only_what_the_index_stored_is_buffered(index_path, redis_cache, monkeypatch):
    monkeypatch.setattr(
        index_batches, "filter_blacklisted_documents", lambda documents: [d for d in documents if "bad" not in d.url]
    )

    combined_search.index_staan_results([staan("Bad", "https://bad.example/"), staan("Good", "https://good.example/")])

    assert [document.url for document in buffered(redis_cache)] == ["https://good.example/"]
    assert {url for _, url, _, _ in all_documents(index_path)} == {"https://good.example/"}


def test_a_url_searched_again_adds_nothing_and_does_not_count_as_a_write(index_path, redis_cache):
    combined_search.index_staan_results([staan("Zebra", "https://z.example/", "Striped.")])
    combined_search.index_staan_results([staan("Zebra", "https://z.example/", "Another snippet.")])

    assert [document.extract for document in buffered(redis_cache)] == ["Striped."]
    assert redis_cache.get(staan_copies.WRITES_KEY) == b"1"


def test_a_redis_failure_does_not_fail_the_write(index_path, settings):
    settings.CACHES = {
        "default": {
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": "redis://127.0.0.1:1/0",
            "OPTIONS": {"CLIENT_CLASS": "django_redis.client.DefaultClient"},
        }
    }

    assert combined_search.index_staan_results([staan("Zebra", "https://z.example/")]) == {"https://z.example/"}
    assert ("zebra", "https://z.example/", "Zebra", DocumentSource.STAAN_INDEXED) in all_documents(index_path)


def test_a_full_buffer_drops_new_copies(index_path, redis_cache, monkeypatch):
    monkeypatch.setattr(staan_copies, "MAX_BUFFER_SIZE", 1)
    search("zebra", count=2)

    assert redis_cache.hlen(staan_copies.BUFFER_KEY) == 1


def test_the_upload_is_one_shuffled_object_of_every_copy_that_empties_the_buffer(index_path, redis_cache, uploads):
    search("zebra crossing", count=staan_copies.MIN_WRITES)
    copies = set(redis_cache.hvals(staan_copies.BUFFER_KEY))

    call_command("upload_staan_copies")

    ((name, uploaded),) = uploads
    assert "/staan-results/combined-search/" in name
    uploaded_copies = [Document(**document) for document in uploaded["documents"]]
    assert {staan_copies._entry(document).encode() for document in uploaded_copies} == copies
    assert len(uploaded_copies) == len(copies) == staan_copies.MIN_WRITES
    assert redis_cache.hlen(staan_copies.BUFFER_KEY) == 0
    assert redis_cache.get(staan_copies.WRITES_KEY) == b"0"


def test_the_upload_is_shuffled(index_path, redis_cache, uploads, monkeypatch):
    search("zebra", count=staan_copies.MIN_WRITES)
    shuffled = []
    monkeypatch.setattr(staan_copies.random.SystemRandom, "shuffle", lambda self, entries: shuffled.append(entries))

    staan_copies.upload_staan_copies(NOW)

    ((_, uploaded),) = uploads
    assert shuffled and [d["url"] for d in shuffled[0]] == [d["url"] for d in uploaded["documents"]]


def test_replaying_the_upload_through_index_documents_restores_the_copies(index_path, redis_cache, uploads, tmp_path):
    search("zebra crossing", count=staan_copies.MIN_WRITES)
    staan_copies.upload_staan_copies(NOW)
    restored_path = create_index(tmp_path / "restored.tinysearch")

    ((_, uploaded),) = uploads
    index_documents([Document(**document) for document in uploaded["documents"]], restored_path)

    assert documents_by_page(restored_path) == documents_by_page(index_path)


def test_too_few_writes_wait_for_the_next_hour(index_path, redis_cache, uploads):
    search("zebra", count=staan_copies.MIN_WRITES - 1)

    assert staan_copies.upload_staan_copies(NOW) is None
    assert uploads == []

    search("okapi")
    staan_copies.upload_staan_copies(NOW)

    ((_, uploaded),) = uploads
    assert len(uploaded["documents"]) == staan_copies.MIN_WRITES


def test_copies_buffered_during_the_upload_are_kept_for_the_next(index_path, redis_cache, uploads, monkeypatch):
    search("zebra", count=staan_copies.MIN_WRITES)
    record = bucket.upload

    def upload_while_searching(data, name):
        search("okapi")
        record(data, name)

    monkeypatch.setattr(bucket, "upload", upload_while_searching)
    staan_copies.upload_staan_copies(NOW)

    assert [document.title for document in buffered(redis_cache)] == ["okapi 0"]
    assert redis_cache.get(staan_copies.WRITES_KEY) == b"1"


def test_a_failed_upload_keeps_the_copies_for_the_next(index_path, redis_cache, uploads, monkeypatch):
    search("zebra", count=staan_copies.MIN_WRITES)
    record = bucket.upload

    def failing_upload(data, name):
        raise ConnectionError("The bucket went away")

    monkeypatch.setattr(bucket, "upload", failing_upload)
    with pytest.raises(ConnectionError):
        staan_copies.upload_staan_copies(NOW)

    search("okapi")
    monkeypatch.setattr(bucket, "upload", record)
    staan_copies.upload_staan_copies(NOW)

    ((_, uploaded),) = uploads
    assert len(uploaded["documents"]) == staan_copies.MIN_WRITES + 1


def test_a_search_repeated_while_its_copies_wait_does_not_count_as_a_write(index_path, redis_cache, uploads):
    search("zebra")
    staan_copies.upload_staan_copies(NOW)
    search("zebra")

    assert redis_cache.hlen(staan_copies.BUFFER_KEY) == 1
    assert redis_cache.get(staan_copies.WRITES_KEY) == b"1"


def test_a_count_whose_copies_were_evicted_is_dropped(index_path, redis_cache, uploads):
    search("zebra", count=staan_copies.MIN_WRITES - 1)
    redis_cache.delete(staan_copies.BUFFER_KEY)
    search("okapi")

    assert staan_copies.upload_staan_copies(NOW) is None


def test_an_evicted_buffer_is_not_uploaded(index_path, redis_cache, uploads):
    search("zebra", count=staan_copies.MIN_WRITES)
    redis_cache.delete(staan_copies.BUFFER_KEY)

    assert staan_copies.upload_staan_copies(NOW) is None
    assert uploads == []
