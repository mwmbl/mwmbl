# Issue #810: A central batch server for crawlers

Volunteer crawlers each pick their own URLs, so big sites are crawled shallowly and
repeatedly (Wikipedia, GitHub, docs.rs), and nothing records what was handed out. When this
is finished, a new Rust service, `mwmbl-batch-server`, runs on the crawl box (2 vCPU, 4 GB),
separate from the index box. It hands each crawler batches of URLs from a central frontier
with per-domain rates, checks that what comes back is what it handed out, and sends a 5%
sample of URLs to two different users so their agreement can be tracked.

**Flow**

1. A crawler asks the batch server for a batch (`POST /v1/batches`, `X-API-Key`). It gets
   up to 100 URLs, with a deadline, and at most a few URLs per domain.
2. The crawler crawls them and posts the results to that batch
   (`POST /v1/batches/{id}/results`). Each result carries the URL it was asked for
   (`requested_url`), and the post carries the links the pages had.
3. The batch server drops results for URLs the batch did not contain, and records what
   happened to each URL in the batch. It forwards the kept results to the main API's
   existing `POST /api/v1/crawler/results`, with the crawler's own key. It does this before
   answering the crawler, so a 503 from the index reaches the crawler as now. URLs not
   returned by the deadline go back in the frontier.
4. A random 5% of URLs also go into a batch for a second, different user. The crawlers can't
   tell which ones. The index already merges copies of a URL and records a
   `CrawlerAgreement` when a copy comes from another user, so nothing new is needed to
   track agreement or to deduplicate.

**Decisions**

- **Storage.** SQLite (`rusqlite`, WAL) on disk holds the frontier, the batches and each
  URL's crawl state. URL lists the size of the 7M Wikipedia articles stay out of RAM. Only
  crawled URLs are marked crawled, which avoids the seen-is-crawled bug in the crawler's
  `BloomDatabase`.
- **Politeness.** Each domain has one rate, shared by all crawlers: one fetch every 5 s by
  default, set per domain for big sites. The crawler still obeys robots.txt.
- **URL sources.** The frontier takes the links crawlers report, URL lists loaded with a
  CLI subcommand (Wikipedia's article list, sitemaps), and the curated and top domains as
  seeds. The server canonicalises URLs as it takes them in (lowercase host, no fragment, no
  default port).
- **No Django changes.** The batch server checks keys with the existing
  `GET /api/v1/platform/user` and caches the answer. It forwards results with the
  crawler's key, so `/results` keeps enforcing crawl scope, the minimum version, the
  blacklist, stats, devices and the bucket upload.
- **Rollout.** Batch mode is opt-in in the crawler at first, then becomes the default.
  Direct `POST /results` keeps working throughout.

The crawler-side bloom bug (point 2 in the third comment) is a separate fix and does not
wait for this plan.

## PR 1: Batch server crate, store and auth
**Estimated added lines:** ~400
**Files:** rust/batch_server/{Cargo.toml,src/main.rs,src/lib.rs,src/api.rs,src/store.rs,src/auth.rs}, Makefile, rust/README.md

Create a new axum crate, modelled on `rust/index_server`. It has a clap config (database
path, main API URL, listen address), a `GET /v1/health`, a SQLite schema, and an auth
extractor. The extractor checks `X-API-Key` against `GET /api/v1/platform/user` and caches
the user's id for 10 minutes. Add the crate to `make rust-core`. It follows
`rust/AGENTS.md`.

- The crate passes clippy with the lint block. Its tests run in `make rust-core`.
- A key the main API rejects gets 401. A cached key makes no second call.

## PR 2: Frontier, domain rates and batch handout
**Estimated added lines:** ~450
**Files:** rust/batch_server/src/{frontier.rs,batches.rs,api.rs,main.rs}, tests

Add a `frontier` table (url, domain, priority, next_crawl_at) and a `domains` table (delay,
next_fetch_at). `POST /v1/batches` takes the best URLs from domains that are due, at most
`MAX_URLS_PER_DOMAIN_PER_BATCH` from each. It records the batch, its user and its URLs with
a deadline, and moves each domain's next fetch on. Add the subcommands
`load-urls <file> [--priority]` and `set-domain-delay <domain> <seconds>`.

- A domain is never handed out faster than its rate, across any number of crawlers.
- A loaded URL list is handed out in full over time, long URLs included.
- A URL in an open batch is not handed out again before its deadline.

## PR 3: Results intake and forwarding
**Estimated added lines:** ~400
**Files:** rust/batch_server/src/{results.rs,forward.rs,batches.rs,api.rs}, tests

Add `POST /v1/batches/{id}/results`. Only the user the batch was given to may post to it.
Keep the results whose `requested_url` is in the batch and count the rest against the
user. Forward the kept results to `/api/v1/crawler/results` with the crawler's key, and
pass its status back. Once that succeeds, record each URL as crawled (next crawl in 32 days),
errored or missing. A periodic task puts the URLs of expired batches back in the frontier.

- Results for URLs not in the batch never reach the index.
- A 503 from the main API leaves the batch open and reaches the crawler as a 503.
- An expired batch's unreturned URLs are handed out again.

## PR 4: Link intake
**Estimated added lines:** ~250
**Files:** rust/batch_server/src/{links.rs,canonical.rs,results.rs}, tests

Canonicalise the posted links, drop the domains `mwmbl_core`'s blacklist providers block,
cap how many links one page adds per domain, and `INSERT OR IGNORE` the rest into the
frontier in one transaction.

- `http://x/a/` and `http://X/a/#b` become one frontier row.
- Blacklisted domains never enter the frontier.

## PR 5: Agreement sampling
**Estimated added lines:** ~150
**Files:** rust/batch_server/src/{sampling.rs,batches.rs}, tests

When a URL is handed out, mark it as sampled with probability `SAMPLE_RATE` (0.05), and
queue it for one more batch, which must go to a different user. Agreement is then recorded
by the index as it is now.

- A sampled URL goes to exactly two different users.
- The batch response doesn't show which URLs are sampled.

## PR 6: Crawler batch mode
**Estimated added lines:** ~450
**Files:** rust/crawler/src/{batch_client.rs,crawler.rs,batch.rs,main.rs}, rust/crawler/fixtures/, rust/crawler/Cargo.toml

Add `--batch-server <url>` (`MWMBL_BATCH_SERVER`). When it is set, the crawler fetches
batches in place of its local `SharedURLQueue`. It crawls them through the existing
`crawl` with its robots cache and delays, and posts each batch's results, with
`requested_url` and links, back to that batch. While the batch server can't be reached, it
logs the failure and retries with backoff. Add a contract fixture, and raise the crawler's
minor version.

- With the flag unset, the crawler behaves as it does now.
- With it set, the crawler crawls only URLs it was handed.

## PR 7: Deploy to the crawl box
**Estimated added lines:** ~200
**Files:** Dockerfile.batch-server, docker-compose-batch-server.yml, .github/workflows/deploy-batch-server.yml, deploy/batch-server/README.md

Build a Docker image and a compose file that runs the batch server, with a volume for the
SQLite file, behind Caddy at `batches.mwmbl.org`. Add a deploy workflow for changes to
`rust/batch_server`, and a runbook covering loading the Wikipedia article list, setting
domain delays, and SQL queries for coverage and per-user missing or off-batch counts.

- A fresh box comes up from the runbook alone.
- A health check gates the deploy.

## PR 8: Batch mode by default
**Estimated added lines:** ~80
**Files:** rust/crawler/src/main.rs, rust/crawler/Cargo.toml, rust/crawler/README.md, mwmbl/crawler/README.md, docs/plans/issue-810-batch-server.md

Make `https://batches.mwmbl.org` the crawler's default batch server, document the flow,
and delete this plan.

- New crawlers use batch mode with no configuration.
- This file is deleted. Closes #810.
