"""
Write crawled documents into the index.
"""

from collections import Counter, defaultdict
from datetime import datetime, timezone
from logging import getLogger
from typing import Collection, Iterable
from urllib.parse import unquote

from mwmbl.crawler.batch import HashedBatch
from mwmbl.indexer.blacklist_snapshot import get_snapshot_blacklist
from mwmbl.indexer.index import prepare_url_for_tokenizing
from mwmbl.indexer.index_client import IndexedDocuments, IndexedURLs, client_for
from mwmbl.indexer.page_classifier import EXPLICIT_SEXUAL, is_explicit
from mwmbl.indexer.page_rules import matching_rule_category
from mwmbl.tinysearchengine.indexer import (
    Document,
    DocumentSource,
    PageError,
    TinyIndex,
    cleaned_document,
)
from mwmbl.tokenizer import get_bigrams, tokenize
from mwmbl.utils import get_domain

logger = getLogger(__name__)

# What an external result's source becomes in the search index. Only Staan's results are
# kept with one, under a source of their own - see DocumentSource.STAAN_INDEXED.
INDEXED_SOURCES = {DocumentSource.STAAN: DocumentSource.STAAN_INDEXED}


def get_documents_from_batches(batches: Collection[HashedBatch]) -> Iterable[Document]:
    for batch in batches:
        for item in batch.items:
            page = item.page
            if page is not None and not page.links_only:
                yield Document(
                    page.title,
                    item.url,
                    page.extract,
                    last_crawled=int(item.timestamp / 1000),
                )


def get_url_score(url):
    # TODO: compute a proper score for each document
    return 1 / len(url)


def index_batches(batch_data: Collection[HashedBatch], index_path: str) -> Counter:
    start_time = datetime.now(timezone.utc)
    documents = list(get_documents_from_batches(batch_data))
    indexed = index_documents(documents, index_path)
    logger.info(f"Indexing took {indexed.end_time - start_time}")
    return indexed.new_page_doc_counts


def index_documents(documents, index_path) -> IndexedDocuments:
    """The common choke point every indexing path (the trusted-crawler POST /results
    endpoint, seed and image results, Staan copies, replay) goes through, so
    this is where the blacklist is enforced. Crawling/link-discovery also check the
    blacklist (the crawler's URL queue) but only to stop *new* crawling -
    a /results submission can contain a blacklisted domain's pages regardless of whether that domain was ever handed out to be crawled (e.g. a
    browser-extension user organically visiting the site), so indexing needs its own check
    rather than relying on those upstream gates.

    The check reads the published snapshot rather than constructing the remote providers.
    POST /crawler/results calls this from a gunicorn worker, and the providers download
    tens of megabytes and hold ~156 MB of domain strings for the process's life - see
    blacklist_snapshot.

    The index server does the rest, after the blacklist and the cleaning here: it indexes
    with no blacklist of its own."""
    return client_for(index_path).index_documents(_cleaned_documents(documents))


def index_new_documents(documents, index_path) -> IndexedURLs:
    """index_documents, returning which URLs it stored and which of those the index lacked.

    A URL counts as new when none of the pages it is written to held it beforehand. Those
    are the pages its tokens hash to, so an earlier copy of the same page lives there too.
    The server reads both as it writes, so a document the store trimmed, or one the
    blacklist dropped, is in neither.
    """
    return index_documents(documents, index_path).urls


def _cleaned_documents(documents) -> list[Document]:
    documents = filter_blacklisted_documents(documents)
    # Cleaned here rather than at each of the paths above, for the same reason the
    # blacklist is: every one of them takes its text from somewhere outside, and a title or
    # an extract holding a character that cannot be stored costs the whole page it would be
    # written to - a page that is shared with documents from everywhere else.
    return [cleaned_document(document) for document in documents]


def filter_blacklisted_documents(documents: list[Document]) -> list[Document]:
    domains_by_url = {}
    for document in documents:
        try:
            domains_by_url[document.url] = get_domain(document.url)
        except ValueError:
            # Unparseable URL - keep it, matching rank.find_blacklisted_urls.
            continue

    snapshot_blacklist = get_snapshot_blacklist()
    blacklisted_domains = snapshot_blacklist.filter_blacklisted(domains_by_url.values())
    blocked_urls = snapshot_blacklist.filter_blocked_urls(document.url for document in documents)
    kept = []
    for document in documents:
        domain = domains_by_url.get(document.url)
        if domain in blacklisted_domains:
            logger.info(f"Skipping indexing for blacklisted domain {domain}: {document.url}")
            continue
        if document.url in blocked_urls:
            logger.info(f"Skipping indexing for blocked URL {document.url}")
            continue
        if is_harmful(document):
            continue
        kept.append(document)
    return kept


def is_harmful(document: Document) -> bool:
    """Whether the explicit-page classifier flags the document or a page rule matches it.

    Only this submitted copy is dropped: a copy already in the index stays, and no BlockedUrl
    is made. A crawler that sends a spoofed harmful title for someone else's URL can therefore
    only keep its own submission out of the index.
    """
    explicit = is_explicit(document.title, document.url)
    category = EXPLICIT_SEXUAL if explicit else matching_rule_category(document.title, document.url)
    if category is not None:
        logger.info(f"Skipping indexing for {category} page {document.url}")
    return category is not None


def index_pages(index_path: str, page_documents: dict[int, list[Document]]) -> Counter:
    """Merge each page's documents into it, as filed: unlike index_documents, they are
    already under their terms, and the blacklist is not applied."""
    return client_for(index_path).index_pages(page_documents)


def _document_token_set(doc: Document) -> set[str]:
    """Unigram tokens of a document's title, URL and extract (no bigrams)."""
    prepared_url = prepare_url_for_tokenizing(unquote(doc.url))
    return set(tokenize(doc.title)) | set(tokenize(prepared_url)) | set(tokenize(doc.extract))


def index_results_against_query(documents: list[Document], query: str, index_path: str) -> int:
    """index_new_results_against_query, returning how many URLs it added."""
    return len(index_new_results_against_query(documents, query, index_path))


def index_new_results_against_query(documents: list[Document], query: str, index_path: str) -> set[str]:
    """Index each document against the query unigrams/bigrams it matches.

    A query term matches a document when all of the term's words are present in
    the document's token set (unigram: the token; bigram: both words, in any
    order). Matching docs are stored against that term via index_pages(). Returns the distinct URLs newly
    added to the index.

    The count is computed in the read pass, before the server stores anything, so a candidate
    later dropped by URL/title dedup or by the full-page trim is still counted;
    the figure is therefore a slight upper bound on what is persisted.

    Harmful pages are dropped here rather than by the caller: Super Search reaches the index
    only through this, with pages it crawled itself as well as those its sources returned.
    """
    tokens = tokenize(query)
    # The guard comes first: is_harmful reads the title, and Super Search's results can lack one.
    documents = [document for document in documents if document.url and document.title and not is_harmful(document)]
    if not tokens or not documents:
        return set()

    # term string -> the set of words that must all be present to match.
    query_terms: dict[str, frozenset[str]] = {t: frozenset((t,)) for t in tokens}
    for bigram in get_bigrams(len(tokens), tokens):
        query_terms[bigram] = frozenset(bigram.split())

    # Read pass: build per-page candidates and track which (term, url) are new.
    page_documents: dict[int, list[Document]] = defaultdict(list)
    new_urls: set[str] = set()
    with TinyIndex(Document, index_path, "r") as indexer:
        existing_keys: dict[int, set[tuple]] = {}
        for doc in documents:
            doc_tokens = _document_token_set(doc)
            # This path does not go through index_documents, so it cleans its own text.
            cleaned = cleaned_document(doc)
            for term, words in query_terms.items():
                if not (words <= doc_tokens):
                    continue
                page = indexer.get_key_page_index(term)
                page_documents[page].append(
                    Document(
                        cleaned.title,
                        cleaned.url,
                        cleaned.extract,
                        term=term,
                        last_crawled=cleaned.last_crawled,
                        source=INDEXED_SOURCES.get(cleaned.source),
                    )
                )
                if page not in existing_keys:
                    try:
                        existing_keys[page] = {(d.term, d.url) for d in indexer.get_page(page)}
                    except PageError:
                        # It only decides whether a URL counts as new; the server reads the
                        # page itself when it writes.
                        logger.warning("Could not read index page %d while counting new URLs", page)
                        existing_keys[page] = set()
                if (term, doc.url) not in existing_keys[page]:
                    new_urls.add(doc.url)

    if page_documents:
        index_pages(index_path, page_documents)  # reuse the existing write path
    return new_urls


def index_widget_documents(documents_with_keys: Iterable[tuple[Document, str]], index_path: str) -> Counter:
    """Write each widget document under its key (see mwmbl.widgets.keys.storage_key).

    Not index_documents: a widget is filed under its key alone, not under the terms of its
    text, and its source says what it is. They come from reviewed provider specs rather than
    from the crawl, so the blacklist the crawl's paths enforce is not applied here.
    """
    page_documents = defaultdict(list)
    with TinyIndex(Document, index_path, "r") as indexer:
        for document, key in documents_with_keys:
            cleaned = cleaned_document(document)
            widget_document = Document(
                cleaned.title, cleaned.url, cleaned.extract, term=key, source=DocumentSource.WIDGET
            )
            page_documents[indexer.get_key_page_index(key)].append(widget_document)
    return index_pages(index_path, page_documents)
