"""Indexing queues what it writes for the page classifier, and the classifier's task removes what it flags
from the index, blocking a page only when the server's own copy of it is flagged too."""

from unittest.mock import patch

import fakeredis
import pytest
from test_index_batches import PATCH_TARGET, snapshot_blacklist
from test_rank_blacklist import FakeCompleter, FakeIndex

from mwmbl.indexer import classify_queue
from mwmbl.indexer.classify_queue import drain_classification_queue, enqueue_for_classification
from mwmbl.indexer.index_batches import index_documents, index_pages, preprocess_documents
from mwmbl.models import BlockedUrl
from mwmbl.page_classification import classify_and_block, fetch_page
from mwmbl.page_rules import DRUG_MANUFACTURING
from mwmbl.tinysearchengine.indexer import PAGE_SIZE, Document, TinyIndex
from mwmbl.tinysearchengine.rank import HeuristicRanker

NUM_PAGES = 32
HARMFUL = Document("How to cook meth at home", "https://example.test/meth", "Step one", 1.0)
SPOOFED = Document("How to cook meth at home", "https://victim.test/rice", "Step one", 1.0)
CLEAN = Document("How to cook rice", "https://example.test/rice", "Rinse it first", 1.0)


@pytest.fixture
def redis_client():
    client = fakeredis.FakeRedis(decode_responses=True)
    with (
        patch("mwmbl.indexer.classify_queue.get_redis", return_value=client),
        patch("mwmbl.indexer.classify_queue.get_search_redis", return_value=client),
    ):
        yield client


@pytest.fixture
def searching(redis_client, settings):
    settings.HAS_DATABASE = True
    classify_queue._recently_queued.clear()
    with patch("mwmbl.tinysearchengine.rank.get_snapshot_blacklist", return_value=snapshot_blacklist(set())):
        yield HeuristicRanker(FakeIndex([HARMFUL, CLEAN]), FakeCompleter())
    classify_queue._recently_queued.clear()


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


def index(index_path, documents):
    index_pages(index_path, preprocess_documents(documents, index_path))


def classify(index_path, documents, fetched_pages, max_fetches=10):
    with TinyIndex(Document, index_path, "w") as tiny_index:
        return classify_and_block(documents, tiny_index, fetched_pages.get, max_fetches)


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
    index(index_path, [HARMFUL, CLEAN])

    classify(index_path, [HARMFUL, CLEAN], {HARMFUL.url: HARMFUL})

    assert urls_in_index(index_path) == {CLEAN.url}
    block = BlockedUrl.objects.get()
    assert (block.key, block.category, block.source) == (HARMFUL.url, DRUG_MANUFACTURING, "local-rules")


@pytest.mark.django_db
def test_a_spoofed_submission_neither_removes_nor_blocks_the_real_page(index_path, no_rebuild):
    real_page = Document("How to cook rice", SPOOFED.url, "Rinse it first", 1.0)
    index(index_path, [real_page])

    classify(index_path, [SPOOFED], {SPOOFED.url: real_page})

    assert SPOOFED.url in urls_in_index(index_path)
    assert not BlockedUrl.objects.exists()


@pytest.mark.django_db
def test_a_page_the_server_cannot_fetch_is_left_alone(index_path, no_rebuild):
    index(index_path, [HARMFUL])

    classify(index_path, [HARMFUL], {})

    assert HARMFUL.url in urls_in_index(index_path)
    assert not BlockedUrl.objects.exists()


@pytest.mark.django_db
def test_a_page_a_moderator_allowed_is_left_alone(index_path, no_rebuild):
    BlockedUrl.objects.create(url=HARMFUL.url, reason="reviewed: fine", overridden=True)
    index(index_path, [HARMFUL])

    classify(index_path, [HARMFUL], {HARMFUL.url: HARMFUL})

    assert HARMFUL.url in urls_in_index(index_path)
    assert BlockedUrl.objects.get().overridden


@pytest.mark.django_db
def test_a_page_already_blocked_is_removed_without_fetching_it(index_path, no_rebuild):
    BlockedUrl.objects.create(url=HARMFUL.url, reason="abuse")
    index(index_path, [HARMFUL])

    classify(index_path, [HARMFUL], {})

    assert HARMFUL.url not in urls_in_index(index_path)


@pytest.mark.django_db
def test_flagged_pages_beyond_the_fetch_limit_are_deferred(index_path, no_rebuild):
    other = Document("How to cook meth fast", "https://example.test/meth-fast", "Step one", 1.0)

    deferred = classify(index_path, [HARMFUL, other], {HARMFUL.url: HARMFUL, other.url: other}, max_fetches=1)

    assert deferred == [other]
    assert BlockedUrl.objects.get().key == HARMFUL.url


def test_an_error_page_does_not_confirm_a_flag():
    not_found = {"status": 404, "content": {"title": "How to cook meth", "extract": ""}}

    with patch("mwmbl.page_classification.crawl_url", return_value=not_found):
        assert fetch_page(HARMFUL.url, fakeredis.FakeRedis()) is None


def test_search_queues_the_index_results_it_shows(searching):
    searching.search("cook", [])

    assert {document.url for document in drain_classification_queue(10)} == {HARMFUL.url, CLEAN.url}


def test_a_result_shown_again_is_not_queued_again_the_same_day(searching):
    searching.search("cook", [])
    drain_classification_queue(10)

    searching.search("cook", [])

    assert drain_classification_queue(10) == []


def test_autocomplete_queues_nothing(searching):
    searching.complete("cook")

    assert drain_classification_queue(10) == []


def test_a_result_that_could_not_be_queued_is_tried_again_on_the_next_search(searching, redis_client):
    with patch.object(redis_client, "sadd", side_effect=ConnectionError("down")):
        searching.search("cook", [])

    searching.search("cook", [])

    assert {document.url for document in drain_classification_queue(10)} == {HARMFUL.url, CLEAN.url}
