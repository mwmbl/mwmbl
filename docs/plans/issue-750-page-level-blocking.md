# Issue #750: Implement page-level checking/blocking

Blocking domains is not enough: an otherwise acceptable domain can host a page with
explicit sexual content, weapon or explosive construction, drug manufacture or self-harm
instructions. Moderators can already block one URL (`BlockedUrl`), and the server enforces
those blocks when indexing, at retrieval and in the background purge, but nothing finds
such pages automatically and the crawlers never see URL blocks at all.

When this is finished, a pluggable page classifier (`settings.PAGE_CLASSIFIER`) checks the
pages we index, and every page it blocks becomes a `BlockedUrl` with its category and
source. That table stays the single list of blocked pages: the server enforces it through
the blacklist snapshot, the crawlers download it and neither fetch nor index what it holds,
and a moderator who finds a false positive marks the block overridden so it is neither
enforced nor re-created. The first classifier is local rules over the title and URL - free,
and no URL leaves our servers. An external API (URL Classification API, Website
Categorization API) is one more class behind the same interface, which is why
classification runs in a background task and never on a request.

## PR 1: A page classifier, and blocks that record where they came from (Done)
**Estimated added lines:** ~400
**Files:** mwmbl/page_classification.py, mwmbl/page_rules.py, mwmbl/models.py, mwmbl/migrations/0054_*.py, mwmbl/admin.py, mwmbl/indexer/blacklist_snapshot.py, mwmbl/settings_common.py, test/test_page_rules.py, test/test_blocked_urls.py

- The `PageClassifier` interface, chosen by `settings.PAGE_CLASSIFIER`, and a local rules
  classifier for the categories the issue says to block outright.
- `BlockedUrl` gains `source` (a moderator, or the classifier's name), `category` and
  `overridden`; the snapshot holds only blocks that are not overridden.
- `record_blocks` stores a classifier's verdicts as BlockedUrls without touching any URL
  that already has one, so an overridden block is never re-created.

## PR 2: Classify what is indexed, in the background (Done)
**Estimated added lines:** ~300
**Files:** mwmbl/indexer/classify_queue.py, mwmbl/indexer/index_batches.py, mwmbl/background.py, mwmbl/apps.py, mwmbl/settings_common.py, test/test_classify_queue.py

Indexing queues the documents it writes on a Redis set, as retrieval queues documents for
the purge. A repeating task drains it and classifies each batch. A submitted document is
only what its submitter claims, so the server fetches each flagged page itself (a capped
number per run, deferring the rest) and only a page whose fetched copy is flagged too is
removed from the index and blocked: a forged submission must not be able to take someone
else's page out of search. Pages a moderator has decided about are not fetched.

- Queueing never raises and never touches a search or `/results` response.
- A blocked page is gone from the index after the next run, and from every other copy's
  results after the snapshot rebuild.

## PR 3: Publish the blocked URLs to crawlers (Done)
**Estimated added lines:** ~150
**Files:** mwmbl/crawler/app.py, test/test_crawler_blocked_urls.py

An endpoint beside `/api/v1/crawler/curated-domains` that lists the blocks in force as the
snapshot's 64-bit hashes of their keys (`mwmbl.blocked_urls.url_block_key`), so a crawler
matches a URL the same way the server does. Hashes, because the list is public and a list
of the URLs would be a directory of the pages blocked for child abuse or bomb-making.

## PR 4: Make the crawler skip blocked URLs (Done)
**Estimated added lines:** ~300
**Files:** rust/mwmbl_core/src/blacklist.rs, rust/mwmbl_core/src/blacklist_providers.rs, rust/mwmbl_core/src/indexer.rs, rust/crawler/src/blocked_urls.rs, rust/crawler/src/curated_domains.rs, rust/crawler/src/retrieve.rs, rust/crawler/Cargo.toml

The crawler downloads the list with the curated domains, refreshes it on the same schedule,
and neither fetches nor indexes a blocked URL. Raises the crawler version.

- The hash is computed exactly as the server does, checked against the test vector in
  `test/test_crawler_blocked_urls.py`.

## PR 5: Classify pages already in the index
**Estimated added lines:** ~150
**Files:** mwmbl/tinysearchengine/rank.py, mwmbl/indexer/classify_queue.py, test/test_rank_blacklist.py

Pages indexed before the classifier existed are only checked when re-crawled. Retrieval
queues the documents it returns that this process has not queued recently, so the pages
people actually see are classified first.
