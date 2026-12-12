from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import fakeredis
import pytest

from mwmbl.indexer.blacklist_providers import StaticBlacklistProvider
from mwmbl.indexer.blacklist_snapshot import SnapshotBlacklist
from mwmbl.indexer.index_batches import (
    index_documents,
    index_results_against_query,
    index_widget_documents,
)
from mwmbl.tinysearchengine.indexer import PAGE_SIZE, Document, DocumentSource, TinyIndex

# ---------------------------------------------------------------------------
# index_results_against_query
# ---------------------------------------------------------------------------


def test_index_results_against_query():
    # "rust", "async" and the bigram "rust async" land on distinct pages here,
    # so cross-term URL dedup within a page does not interfere with the asserts.
    num_pages = 64
    a = Document(title="Rust async runtime", url="http://a.example/page", extract="an async runtime")
    b = Document(title="Rust systems guide", url="http://b.example", extract="low level")
    c = Document(title="Async patterns", url="http://c.example", extract="concurrency primitives")
    docs = [a, b, c]

    with TemporaryDirectory() as temp_dir:
        index_path = str(Path(temp_dir) / "temp-index.tinysearch")
        with TinyIndex.create(Document, index_path, num_pages=num_pages, page_size=4096):
            pass

        new_count = index_results_against_query(docs, "rust async", index_path)

        # All three pages are newly added (each matches at least one term).
        assert new_count == 3

        with TinyIndex(Document, index_path, "r") as indexer:
            rust_urls = {d.url for d in indexer.retrieve("rust")}
            async_urls = {d.url for d in indexer.retrieve("async")}
            bigram_urls = {d.url for d in indexer.retrieve("rust async")}

        # Unigram "rust" matches A and B; "async" matches A and C.
        assert rust_urls == {a.url, b.url}
        assert async_urls == {a.url, c.url}
        # The bigram needs both words present, so only A matches.
        assert bigram_urls == {a.url}

        # Re-indexing the same results adds nothing new.
        assert index_results_against_query(docs, "rust async", index_path) == 0


def test_index_results_against_query_keeps_title_only_documents():
    # Title-only results (empty extract) must still be indexed, matching what
    # Super Search now keeps for display. The term is matched via the URL/title
    # token set, so an empty extract should not exclude the document.
    num_pages = 64
    doc = Document(title="Kitsas dictionary", url="https://en.wiktionary.org/wiki/kitsas", extract="")
    docs = [doc]

    with TemporaryDirectory() as temp_dir:
        index_path = str(Path(temp_dir) / "temp-index.tinysearch")
        with TinyIndex.create(Document, index_path, num_pages=num_pages, page_size=4096):
            pass

        new_count = index_results_against_query(docs, "kitsas", index_path)
        assert new_count == 1

        with TinyIndex(Document, index_path, "r") as indexer:
            kitsas_urls = {d.url for d in indexer.retrieve("kitsas")}
        assert kitsas_urls == {doc.url}


# ---------------------------------------------------------------------------
# index_documents: blacklist enforcement
# ---------------------------------------------------------------------------
#
# index_documents() is the common choke point for every path that adds content to the
# index (offline batch processing, the trusted-crawler POST /results endpoint, the
# standalone crawl tool) - crawling/link-discovery only stop *new* crawling of a
# blacklisted domain, they don't stop a submitted batch that already contains one of its
# pages, so indexing needs its own blacklist check.

PATCH_TARGET = "mwmbl.indexer.index_batches.get_snapshot_blacklist"


def snapshot_blacklist(domains: set[str]) -> SnapshotBlacklist:
    """A blacklist backed by the given domains alone.

    index_documents() reads the published snapshot rather than constructing the remote
    providers, so the double it gets has to be a SnapshotBlacklist. Supplying the domains
    as its built-in rules keeps these tests off the snapshot machinery, which
    test_blacklist_snapshot.py covers.
    """
    return SnapshotBlacklist(built_in_rules=StaticBlacklistProvider(domains), redis_client=fakeredis.FakeRedis())


@pytest.fixture
def index_path(tmp_path):
    path = tmp_path / "test.tinysearch"
    TinyIndex.create(item_factory=Document, index_path=str(path), num_pages=10, page_size=PAGE_SIZE)
    return str(path)


def _all_urls(index_path, num_pages=10):
    urls = []
    with TinyIndex(item_factory=Document, index_path=index_path, mode="r") as index:
        for page_index in range(num_pages):
            urls.extend(doc.url for doc in index.get_page(page_index))
    return urls


def test_index_documents_skips_blacklisted_domain(index_path):
    documents = [
        Document(title="Bad", url="https://fineartteens.com/x", extract="teen gallery"),
        Document(title="Good", url="https://example.com/y", extract="a good page"),
    ]

    with patch(PATCH_TARGET, return_value=snapshot_blacklist({"fineartteens.com"})):
        index_documents(documents, index_path)

    urls = _all_urls(index_path)
    assert "https://fineartteens.com/x" not in urls
    assert "https://example.com/y" in urls


def test_index_documents_keeps_everything_when_nothing_blacklisted(index_path):
    documents = [Document(title="Good", url="https://example.com/y", extract="a good page")]

    with patch(PATCH_TARGET, return_value=snapshot_blacklist(set())):
        index_documents(documents, index_path)

    assert "https://example.com/y" in _all_urls(index_path)


def test_index_documents_cleans_text_that_cannot_be_stored(index_path):
    """A UTF-16 client that truncates a title mid-emoji sends half of one, which arrives as
    a lone surrogate. Stored on a page it would cost the whole page, so it is dropped at the
    choke point and the document is indexed like any other."""
    documents = [
        Document(title="Half an emoji \ud83d", url="https://example.com/y", extract="also half \udc00"),
        Document(title="Whole", url="https://example.com/z", extract="a good page"),
    ]

    with patch(PATCH_TARGET, return_value=snapshot_blacklist(set())):
        index_documents(documents, index_path)

    stored = []
    with TinyIndex(item_factory=Document, index_path=index_path, mode="r") as index:
        for page_index in range(10):
            stored += [document for document in index.get_page(page_index) if document.url.endswith("/y")]

    assert stored, "the document was not indexed"
    assert {(document.title, document.extract) for document in stored} == {("Half an emoji ", "also half ")}
    assert "https://example.com/z" in _all_urls(index_path), "the rest of the page was lost"


def test_index_results_against_query_cleans_text_that_cannot_be_stored(index_path):
    """It builds its own documents rather than going through index_documents, so it has to
    clean them itself or lose the page."""
    document = Document(title="Rust \ud83d", url="https://example.com/rust", extract="async \ud83d")

    assert index_results_against_query([document], "rust", index_path) == 1

    with TinyIndex(item_factory=Document, index_path=index_path, mode="r") as index:
        stored = index.retrieve("rust")
    assert [d.title for d in stored] == ["Rust "]


def test_index_results_against_query_skips_an_untitled_document_and_keeps_the_rest(index_path):
    """The harmful-page check reads the title, so an untitled result must be skipped before it."""
    untitled = Document(title=None, url="https://example.com/untitled", extract="rust")
    titled = Document(title="Rust", url="https://example.com/rust", extract="rust")

    assert index_results_against_query([untitled, titled], "rust", index_path) == 1


def test_index_widget_documents_files_them_under_their_key():
    with TemporaryDirectory() as temp_dir:
        index_path = str(Path(temp_dir) / "index.tinysearch")
        with TinyIndex.create(Document, index_path, num_pages=64, page_size=PAGE_SIZE):
            pass
        york = Document("York weather", "https://example.com/york", "Forecast")
        calculator = Document("Calculator", "https://example.com/calc", "Sums")

        index_widget_documents([(york, "widget:weather york"), (calculator, "widget:calculator")], index_path)

        with TinyIndex(Document, index_path) as index:
            [found] = index.retrieve("widget:weather york")
            assert (found.title, found.term, found.source) == (
                "York weather",
                "widget:weather york",
                DocumentSource.WIDGET,
            )
            assert [doc.url for doc in index.retrieve("widget:calculator")] == ["https://example.com/calc"]
            assert index.retrieve("weather") == []
