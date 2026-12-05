"""Removal of specific already-indexed documents from the index.

TinyIndex has no per-document delete: a page is a compressed blob of documents, so
removal means reading the page, dropping the document from the list, and writing the
whole page back. The only hard part is knowing *which* pages to rewrite.

A document is filed under every token that tokenize_document() derives from it - each
token hashes to one page - so a document typically lives on a dozen or more pages, and
removing it from just the page you happened to find it on leaves it retrievable by every
other term. tokenize_document() is a pure function of the url/title/extract/score stored
in the index, so recomputing it recovers that full token set - except for copies indexed
before a change to the tokenizer, under terms it no longer produces. Those are left behind:
retrieval still filters them out, and they are only reachable through terms like
"wikipedia," that no query produces any more.

Not every copy of a document comes from its own tokens, though. index_results_against_query
(Super Search's write, and Combined Search's until it indexed Staan's results as crawled pages)
files documents under the *query's* unigrams and bigrams, and curation files them under the
curated term; those terms are arbitrary and unrecoverable from the document's text. Each
such copy carries the term it was filed under, so the copy that retrieval surfaced is
removed along with the token pages. Other copies of the same URL under other terms are left
for the queries that surface them, which is what makes the loop converge: every purge
removes at least the copy that was queued, so no document can churn through the queue
forever.

With RUN_INDEX_SERVER on, purge_documents_through_server sends the same documents to the
index server as removals: each URL under each term it is filed under. Removal by term is
narrower than the page rewrite here, which also drops copies of the URL that other terms
filed on the same page; those are left for the queries that surface them, like any other
copy under another term.
"""

from collections import defaultdict
from logging import getLogger
from typing import Callable, Iterable, Iterator, Optional

from mwmbl.indexer.index import tokenize_document
from mwmbl.indexer.index_client import IndexClient
from mwmbl.tinysearchengine.indexer import Document, PageError, TinyIndex
from mwmbl.utils import get_domain

logger = getLogger(__name__)


def terms_for_document(document: Document) -> set[str]:
    """Every term this copy of the document is filed under.

    The document's own tokens, plus the term it was filed under if it has one - a query
    term or a curated term, neither of which is derivable from the document's text.
    """
    tokenized = tokenize_document(document.url, document.title, document.extract, document.score)
    terms = set(tokenized.tokens)
    if document.term:
        terms.add(document.term)
    return terms


def pages_for_document(index: TinyIndex, document: Document) -> set[int]:
    """Every page this copy of the document is filed under."""
    return {index.get_key_page_index(term) for term in terms_for_document(document)}


def _still_blocked(
    documents: Iterable[Document],
    is_blacklisted: Optional[Callable[[str], bool]],
    is_blocked_url: Optional[Callable[[str], bool]],
) -> Iterator[Document]:
    """The documents to remove: all of them if `is_blacklisted` is None, otherwise those
    whose domain is still blacklisted or whose URL is still blocked."""
    for document in documents:
        if is_blacklisted is not None:
            try:
                domain = get_domain(document.url)
            except ValueError:
                continue
            still_blocked_by_url = is_blocked_url is not None and is_blocked_url(document.url)
            if not is_blacklisted(domain) and not still_blocked_by_url:
                logger.info("Skipping purge of %s: no longer blacklisted", document.url)
                continue
        yield document


def purge_documents(
    index: TinyIndex,
    documents: Iterable[Document],
    is_blacklisted: Optional[Callable[[str], bool]] = None,
    is_blocked_url: Optional[Callable[[str], bool]] = None,
) -> dict[str, int]:
    """Remove exactly these documents, by URL, from every page they are filed under.

    Returns a count of removed documents by domain.

    Removal is by URL membership, never by re-applying the blacklist to the whole page.
    Common tokens - "com", "you", "the" - hash to pages shared with thousands of
    unrelated documents, so re-testing the page would sweep away blacklisted documents
    that were never in the set we were asked to remove and that nobody has looked at.
    Those will come round again on their own once a query surfaces them.

    `is_blacklisted` re-checks each document before removal, so a domain that came off
    the blacklist between being queued and being purged is left alone. Pass None to skip
    the re-check and remove everything given. A document that is blocked by URL passes the
    re-check whatever its domain, because `is_blocked_url` says it still is.
    """
    target_urls = set()
    pages_to_urls: dict[int, set[str]] = defaultdict(set)
    for document in _still_blocked(documents, is_blacklisted, is_blocked_url):
        target_urls.add(document.url)
        for page_index in pages_for_document(index, document):
            pages_to_urls[page_index].add(document.url)

    # Counted by URL, not by (page, document): one document occupies a dozen or more
    # pages, so counting each removal would report an order of magnitude too many.
    removed_urls_by_domain: dict[str, set[str]] = defaultdict(set)
    for page_index, urls in pages_to_urls.items():
        try:
            with index.page(page_index) as page:
                kept = [d for d in page.documents if d.url not in urls]
                if len(kept) == len(page.documents):
                    # Nothing to remove here, so leave the page alone rather than rewriting it.
                    continue

                for document in page.documents:
                    if document.url in urls:
                        try:
                            removed_urls_by_domain[get_domain(document.url)].add(document.url)
                        except ValueError:
                            removed_urls_by_domain[document.url].add(document.url)
                num_stored = page.store(kept)
                if num_stored < len(kept):
                    logger.warning(
                        "Page %d only held %d of %d documents kept after purging", page_index, num_stored, len(kept)
                    )
        except PageError:
            # The caller has already drained these documents out of the purge queue, so
            # letting one unreadable page propagate would lose the whole batch - including
            # every page that purged cleanly - and it would do so on every run.
            logger.exception("Skipping index page %d while purging", page_index)
            continue

    removed_by_domain = {domain: len(urls) for domain, urls in removed_urls_by_domain.items()}
    if removed_by_domain:
        logger.info(
            "Purged %d documents across %d pages from %d URLs",
            sum(removed_by_domain.values()),
            len(pages_to_urls),
            len(target_urls),
        )
    return removed_by_domain


def purge_documents_through_server(
    client: IndexClient,
    documents: Iterable[Document],
    is_blacklisted: Optional[Callable[[str], bool]] = None,
    is_blocked_url: Optional[Callable[[str], bool]] = None,
) -> int:
    """purge_documents for the index server: removes each document's URL under every term
    it is filed under, and returns how many distinct URLs were removed. The re-check is
    the same as purge_documents'."""
    removals = {
        (term, document.url)
        for document in _still_blocked(documents, is_blacklisted, is_blocked_url)
        for term in terms_for_document(document)
    }
    if not removals:
        return 0
    num_removed = client.remove(sorted(removals))
    logger.info("Purged %d documents through the index server", num_removed)
    return num_removed
