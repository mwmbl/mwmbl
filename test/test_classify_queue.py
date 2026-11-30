"""Indexing queues what it writes for the page classifier, and the classifier's task removes what it flags
from the index, blocking a page only when the server's own copy of it is flagged too."""

from unittest.mock import patch

import fakeredis
import pytest
from test_index_batches import PATCH_TARGET, snapshot_blacklist

from mwmbl.indexer.classify_queue import drain_classification_queue, enqueue_for_classification
from mwmbl.indexer.index_batches import index_documents, index_pages, preprocess_documents
from mwmbl.models import BlockedUrl
from mwmbl.page_classification import classify_and_block
from mwmbl.page_rules import DRUG_MANUFACTURING
from mwmbl.tinysearchengine.indexer import PAGE_SIZE, Document, TinyIndex

NUM_PAGES = 32
HARMFUL = Document("How to cook meth at home", "https://example.test/meth", "Step one", 1.0)
SPOOFED = Document("How to cook meth at home", "https://victim.test/rice", "Step one", 1.0)
CLEAN = Document("How to cook rice", "https://example.test/rice", "Rinse it first", 1.0)


@pytest.fixture
def redis_client():
    client = fakeredis.FakeRedis(decode_responses=True)
    with patch("mwmbl.indexer.classify_queue.get_redis", return_value=client):
        yield client


@pytest.fixture
def index_path(tmp_path):
    path = str(tmp_path / "classify.tinysearch")
    TinyIndex.create(item_factory=Document, index_path=path, num_pages=NUM_PAGES, page_size=PAGE_SIZE)
    return path


@pytest.fixture
def no_rebuild(settings):
    settings.HAS_DATABASE = True
    with patch("mwmbl.page_classification.schedule_blacklist_rebuild"):
        yield


def urls_in_index(index_path):
    with TinyIndex(Document, index_path, "r") as index:
        return {document.url for page in range(NUM_PAGES) for document in index.get_page(page)}


def classify(index_path, documents, fetched_pages):
    index_pages(index_path, preprocess_documents(documents, index_path))
    with TinyIndex(Document, index_path, "w") as index:
        classify_and_block(documents, index, fetched_pages.get)


def test_indexing_queues_what_it_writes(index_path, redis_client, settings):
    settings.HAS_DATABASE = True

    with patch(PATCH_TARGET, return_value=snapshot_blacklist(set())):
        index_documents([HARMFUL, CLEAN], index_path)

    queued = drain_classification_queue(10)
    assert {document.url for document in queued} == {HARMFUL.url, CLEAN.url}


def test_indexing_without_a_database_queues_nothing(index_path, redis_client):
    with patch(PATCH_TARGET, return_value=snapshot_blacklist(set())):
        index_documents([HARMFUL], index_path)

    assert drain_classification_queue(10) == []


def test_queueing_never_raises():
    broken = fakeredis.FakeRedis(decode_responses=True)
    with patch.object(broken, "scard", side_effect=ConnectionError("down")):
        assert enqueue_for_classification([HARMFUL], broken) == 0


@pytest.mark.django_db
def test_a_flagged_page_is_removed_and_blocked_when_the_server_sees_it_too(index_path, no_rebuild):
    classify(index_path, [HARMFUL, CLEAN], {HARMFUL.url: HARMFUL})

    assert urls_in_index(index_path) == {CLEAN.url}
    block = BlockedUrl.objects.get()
    assert (block.key, block.category, block.source) == (HARMFUL.url, DRUG_MANUFACTURING, "local-rules")


@pytest.mark.django_db
def test_a_spoofed_submission_is_removed_but_does_not_block_the_page(index_path, no_rebuild):
    honest_copy = Document("Rice recipes", SPOOFED.url, "Rinse it first")

    classify(index_path, [SPOOFED], {SPOOFED.url: honest_copy})

    assert SPOOFED.url not in urls_in_index(index_path)
    assert not BlockedUrl.objects.exists()


@pytest.mark.django_db
def test_a_page_the_server_cannot_fetch_is_not_blocked(index_path, no_rebuild):
    classify(index_path, [HARMFUL], {})

    assert HARMFUL.url not in urls_in_index(index_path)
    assert not BlockedUrl.objects.exists()
