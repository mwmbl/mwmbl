"""Which pages to block whatever their domain, and how a classifier's blocks are recorded (issue #750).

A domain block can't reach a page on a domain that is otherwise fine, so a classifier looks at
pages one at a time. Which classifier is a setting (PAGE_CLASSIFIER): the local rules in
mwmbl.page_rules today, and an external classification API is one more PageClassifier.

A classifier's blocks are stored as BlockedUrls, the same rows a moderator makes, so there is one
list of blocked pages and everything that enforces a moderator's block enforces a classifier's: the
blacklist snapshot, indexing, retrieval, the purge, and the crawlers. A moderator who disagrees
marks the block overridden rather than deleting it, which keeps the classifier from blocking the
page again.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Sequence

from django.conf import settings
from django.utils.module_loading import import_string

from mwmbl.blocked_urls import url_block_key
from mwmbl.models import BlockedUrl
from mwmbl.signals import schedule_blacklist_rebuild
from mwmbl.tinysearchengine.indexer import Document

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
