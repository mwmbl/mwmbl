import struct
from unittest.mock import patch

import pytest

from mwmbl.indexer.index import tokenize_document
from mwmbl.indexer.index_batches import index_documents, index_results_against_query
from mwmbl.indexer.index_client import client_for
from mwmbl.indexer.purge_blacklisted import purge_documents
from mwmbl.tinysearchengine.indexer import PAGE_SIZE, Document, TinyIndex

NUM_PAGES = 32

BAD = Document(
    title="Bad page about apples",
    url="https://badsite.test/apples",
    extract="apples and oranges and bananas",
    score=1.0,
)
GOOD = Document(
    title="Good page about apples",
    url="https://example.test/apples",
    extract="apples and oranges and bananas",
    score=1.0,
)


@pytest.fixture
def index_path(tmp_path):
    path = str(tmp_path / "purge.tinysearch")
    TinyIndex.create(item_factory=Document, index_path=path, num_pages=NUM_PAGES, page_size=PAGE_SIZE)
    return path


def index(index_path, documents):
    with patch("mwmbl.indexer.index_batches.get_snapshot_blacklist") as no_blacklist:
        no_blacklist.return_value.filter_blacklisted.return_value = set()
        no_blacklist.return_value.filter_blocked_urls.return_value = set()
        index_documents(documents, index_path)


def purge(index_path, documents, **kwargs) -> int:
    return purge_documents(client_for(index_path), documents, **kwargs)


def urls_in_index(index_path):
    with TinyIndex(Document, index_path, "r") as index:
        return [d.url for page in range(NUM_PAGES) for d in index.get_page(page)]


def test_purge_removes_a_document_from_every_term_it_is_filed_under(index_path):
    index(index_path, [BAD, GOOD])
    # The document must be filed on several pages, or this proves nothing.
    assert urls_in_index(index_path).count(BAD.url) > 1

    # One document removed, however many terms it took to do it.
    assert purge(index_path, [BAD]) == 1
    assert BAD.url not in urls_in_index(index_path)


def test_purge_leaves_other_documents_on_shared_pages_alone(index_path):
    """The bad and good documents share almost all their tokens, so they share pages.
    Purging must remove by URL, not by re-testing the page against the blacklist -
    otherwise it sweeps up documents it was never asked to touch."""
    index(index_path, [BAD, GOOD])

    purge(index_path, [BAD])

    urls = urls_in_index(index_path)
    assert BAD.url not in urls
    assert GOOD.url in urls


def test_purge_re_checks_the_blacklist_before_removing(index_path):
    """A domain taken off the blacklist between being queued and being purged must
    survive."""
    index(index_path, [BAD, GOOD])

    assert purge(index_path, [BAD], is_blacklisted=lambda domain: False) == 0
    assert BAD.url in urls_in_index(index_path)


def test_purge_removes_only_the_documents_that_are_still_blacklisted(index_path):
    index(index_path, [BAD, GOOD])

    assert purge(index_path, [BAD, GOOD], is_blacklisted=lambda domain: domain == "badsite.test") == 1

    urls = urls_in_index(index_path)
    assert BAD.url not in urls
    assert GOOD.url in urls


def test_a_url_still_blocked_is_removed_whatever_its_domain(index_path):
    index(index_path, [BAD, GOOD])

    removed = purge(index_path, [GOOD], is_blacklisted=lambda domain: False, is_blocked_url=lambda url: True)

    assert removed == 1
    assert GOOD.url not in urls_in_index(index_path)


def test_purge_of_an_absent_document_is_a_no_op(index_path):
    index(index_path, [GOOD])
    absent = Document(title="Nowhere", url="https://badsite.test/nowhere", extract="nothing", score=1.0)

    assert purge(index_path, [absent]) == 0
    assert GOOD.url in urls_in_index(index_path)


def test_purge_reaches_every_page_when_filing_under_top_terms(index_path, tmp_path, settings):
    # A table of no terms, so every term has the default IDF, 1.0 in steps of 1/1024.
    term_idf_path = tmp_path / "term-idf.bin"
    term_idf_path.write_bytes(b"mwmblidf" + struct.pack("<IHHQ", 1, 1024, 0, 0))
    settings.INDEX_TERM_IDF_PATH = str(term_idf_path)
    settings.INDEX_NUM_TERMS = 1
    index(index_path, [BAD, GOOD])
    # With every IDF equal, the title's terms score highest, and "page about" sorts last of
    # them, so it is BAD's only term: the server filed under top terms, not tokenize_document's.
    with TinyIndex(Document, index_path, "r") as tiny_index:
        pages = {page for page in range(NUM_PAGES) if BAD.url in {d.url for d in tiny_index.get_page(page)}}
        assert pages == {tiny_index.get_key_page_index("page about")}

    assert purge(index_path, [BAD]) == 1
    assert BAD.url not in urls_in_index(index_path)
    assert GOOD.url in urls_in_index(index_path)


# ---------------------------------------------------------------------------
# Copies filed under a term rather than under the document's own tokens
# ---------------------------------------------------------------------------
#
# index_results_against_query files a document under the *query's* terms, and curation
# filed it under the curated term. Those terms are arbitrary, so recomputing
# tokenize_document() does not find them: without the term on the document, the purge
# removes nothing and the next query re-queues it, forever.


def test_purge_removes_the_copy_filed_under_a_query_term(index_path):
    # index_results_against_query matches a query term against the document's *full* token
    # set, but a document is filed under only the first 10 tokens (plus bigrams). "zebra"
    # is past that cut, so it is a term that recomputing tokenize_document never finds.
    wordy = Document(
        title="Bad page about apples",
        url="https://badsite.test/apples",
        extract="apples and oranges and bananas here are many more words including zebra",
        score=1.0,
    )
    assert "zebra" not in tokenize_document(wordy.url, wordy.title, wordy.extract, wordy.score).tokens

    index_results_against_query([wordy], "zebra", index_path)

    with TinyIndex(Document, index_path, "r") as tiny_index:
        assert [d.url for d in tiny_index.retrieve("zebra")] == [wordy.url]

    queued = Document(title=wordy.title, url=wordy.url, extract=wordy.extract, score=wordy.score, term="zebra")
    assert purge(index_path, [queued]) == 1
    assert wordy.url not in urls_in_index(index_path)
