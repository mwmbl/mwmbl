"""Which pages to block whatever their domain, and how a classifier's blocks are recorded (issue #750).

A domain block can't reach a page on a domain that is otherwise fine, so a classifier looks at
pages one at a time. Which classifier is a setting (PAGE_CLASSIFIER): the local rules in
mwmbl.page_rules today, and an external classification API is one more PageClassifier.

A document submitted to POST /results says what its submitter claims the page holds, so a verdict
on it removes that copy from the index but blocks nothing. The server fetches the page itself, and
only a verdict on what it fetched becomes a block: otherwise anyone with a crawler key could block
someone else's page by submitting it under a harmful title.

A classifier's blocks are stored as BlockedUrls, the same rows a moderator makes, so there is one
list of blocked pages and everything that enforces a moderator's block enforces a classifier's: the
blacklist snapshot, indexing, retrieval, the purge, and the crawlers. A moderator who disagrees
marks the block overridden rather than deleting it, which keeps the classifier from blocking the
page again.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from logging import getLogger
from typing import Callable, Optional, Sequence

from django.conf import settings
from django.utils.module_loading import import_string
from redis import Redis

from mwmbl.blocked_urls import url_block_key
from mwmbl.crawler.retrieve import crawl_url
from mwmbl.indexer.purge_blacklisted import purge_documents
from mwmbl.models import BlockedUrl
from mwmbl.signals import schedule_blacklist_rebuild
from mwmbl.tinysearchengine.indexer import Document, TinyIndex

logger = getLogger(__name__)

URL_FIELD_LENGTH = BlockedUrl._meta.get_field("url").max_length


@dataclass(frozen=True)
class PageVerdict:
    category: str
    """One of the categories in mwmbl.page_rules, or a provider's own."""
    reason: str
    """What the classifier saw, for the moderator reviewing the block. At most 200 characters."""


class PageClassifier(ABC):
    name: str
    """Recorded as the source of each block it makes, so a moderator can tell classifiers apart."""

    @abstractmethod
    def classify(self, documents: Sequence[Document]) -> dict[str, PageVerdict]:
        """The documents to block, by URL. A document left out is allowed."""


def get_page_classifier() -> PageClassifier:
    return import_string(settings.PAGE_CLASSIFIER)()


def record_blocks(source: str, verdicts: dict[str, PageVerdict]) -> None:
    """Store these verdicts as BlockedUrls, and schedule the snapshot rebuild that enforces them.

    A URL that already has a block is left alone, whoever made it and whether or not it is
    overridden: a moderator's decision about a page outranks a classifier's.
    """
    verdicts_by_key = {url_block_key(url): (url, verdict) for url, verdict in verdicts.items()}
    existing_keys = set(BlockedUrl.objects.filter(key__in=verdicts_by_key).values_list("key", flat=True))
    new_blocks = [
        # The key identifies the page, so a URL too long for the column is only shortened for display.
        BlockedUrl(url=url[:URL_FIELD_LENGTH], key=key, source=source, category=verdict.category, reason=verdict.reason)
        for key, (url, verdict) in verdicts_by_key.items()
        if key not in existing_keys
    ]
    if not new_blocks:
        return
    # Two runs can classify the same page at once; whichever stores its block second keeps the first's.
    BlockedUrl.objects.bulk_create(new_blocks, ignore_conflicts=True)
    # bulk_create sends no post_save, so the signal that does this for a moderator's block never fires.
    schedule_blacklist_rebuild()


Fetch = Callable[[str], Optional[Document]]


def fetch_page(url: str, redis: Redis) -> Document | None:
    """The page as the server sees it, or None when it can't be fetched."""
    crawled = crawl_url(url, redis)
    content = crawled["content"]
    if content is None:
        return None
    return Document(content["title"], url, content["extract"])


def classify_and_block(documents: list[Document], index: TinyIndex, fetch: Fetch) -> None:
    """Remove the documents the classifier flags from the index, and block those whose pages it flags too."""
    classifier = get_page_classifier()
    verdicts = classifier.classify(documents)
    flagged = [document for document in documents if document.url in verdicts]
    if not flagged:
        return

    purge_documents(index, flagged)
    fetched_pages = [page for page in (fetch(document.url) for document in flagged) if page is not None]
    confirmed = classifier.classify(fetched_pages)
    record_blocks(classifier.name, confirmed)
    logger.info(
        "Classified %d documents: removed %d and blocked %d of their pages",
        len(documents),
        len(flagged),
        len(confirmed),
    )
