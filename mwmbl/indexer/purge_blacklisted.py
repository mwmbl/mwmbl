"""Removal of specific already-indexed documents from the index.

The index server's `remove` takes a URL out of the documents a term retrieves, so the
only hard part is knowing *which* terms a document is filed under.

A document is filed under every token that tokenize_document() derives from it - each
token hashes to one page - so a document typically lives on a dozen or more pages, and
removing it from just the page you happened to find it on leaves it retrievable by every
other term. tokenize_document() is a pure function of the url/title/extract/score stored
in the index, so recomputing it recovers that full token set - except for copies indexed
before a change to the tokenizer, under terms it no longer produces. Those are left behind:
retrieval still filters them out, and they are only reachable through terms like
"wikipedia," that no query produces any more. With INDEX_TERM_IDF_PATH set, the server
files crawled documents under their top terms instead, and a copy filed under one is only
removed when a query surfaces it; retrieval filters out blacklisted results meanwhile.

Not every copy of a document comes from its own tokens, though. index_results_against_query
(Super Search's write, and Combined Search's until it indexed Staan's results as crawled pages)
files documents under the *query's* unigrams and bigrams, and curation files them under the
curated term; those terms are arbitrary and unrecoverable from the document's text. Each
such copy carries the term it was filed under, so the copy that retrieval surfaced is
removed along with the token copies. Other copies of the same URL under other terms are left
for the queries that surface them, which is what makes the loop converge: every purge
removes at least the copy that was queued, so no document can churn through the queue
forever.
"""

from logging import getLogger
from typing import Callable, Iterable, Iterator, Optional

from mwmbl.indexer.index import tokenize_document
from mwmbl.indexer.index_client import IndexClient
from mwmbl.tinysearchengine.indexer import Document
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
    client: IndexClient,
    documents: Iterable[Document],
    is_blacklisted: Optional[Callable[[str], bool]] = None,
    is_blocked_url: Optional[Callable[[str], bool]] = None,
) -> int:
    """Remove exactly these documents, by URL, from every term they are filed under, and
    return how many distinct URLs were removed.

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
    removals = {
        (term, document.url)
        for document in _still_blocked(documents, is_blacklisted, is_blocked_url)
        for term in terms_for_document(document)
    }
    if not removals:
        return 0
    return client.remove(sorted(removals))
