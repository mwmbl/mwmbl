# Issue #810: A central batch server for crawlers

Volunteer crawlers each pick their own URLs, so big sites are crawled shallowly and
repeatedly (Wikipedia, GitHub, docs.rs), nothing records what was handed out, and the
index takes whatever a key holder submits. When this is finished, a new Rust service,
`mwmbl-batch-server`, runs on the crawl box (2 vCPU, 4 GB), separate from the index box.
It hands each crawler batches of URLs from a central frontier with per-domain rates, checks
that what comes back is what it handed out, sends a sample of URLs to two crawlers of
different users to measure agreement, and forwards one deduplicated copy of each page to
the main API for indexing.

**Flow**

1. A crawler asks the batch server for a batch (`POST /v1/batches`, `X-API-Key`). It gets
   up to 100 URLs, with a deadline, and at most a few URLs per domain.
2. The crawler crawls them and posts the results for that batch
   (`POST /v1/batches/{id}/results`). Each result carries the URL it was asked for
   (`requested_url`) as well as the URL it ended on, plus the links it found and any errors.
3. The batch server accepts only results for the batch's URLs. Any other URL is rejected
   and counted against the user. URLs not returned by the deadline go back in the frontier.
4. About 5% of URLs, picked at random and invisible to the crawler, go into batches for two
   different users. Their results wait until both copies are in, or until a timeout. The
   server then scores them with `mwmbl_core::agreement` and forwards one copy. If the copies
   disagree, a third user gets the URL and the majority wins.
5. The forwarder sends accepted pages to the main API in bulk, through a durable outbox. It
   names the user who crawled each page, so stats, devices and the bucket upload work as
   they do now, and it sends the agreements with them.

**Decisions**

- **Storage.** SQLite (`rusqlite`, WAL) on the crawl box's disk holds the frontier,
  batches, per-URL crawl state and the outbox. Data the size of the 7M Wikipedia articles
  stays on disk, not in RAM. An in-memory bloom filter of the URLs already known screens
  link intake (about 57 links per page) before it touches SQLite. Only URLs that were
  crawled are marked crawled, which avoids the seen-is-crawled bug in the crawler's
  `BloomDatabase`.
- **Politeness.** Each domain has one central lease: a rate shared by all crawlers
  (default one fetch every 5 s, set per domain for big sites such as en.wikipedia.org). The
  crawler still obeys robots.txt and its own delays.
- **URL sources.** The frontier takes links that crawlers report, URL lists loaded by a CLI
  subcommand (Wikipedia's article list, sitemaps), and the curated and top domains as seeds.
  The server canonicalises URLs as it takes them in (lowercase host, no fragment, no default
  port, `http`→`https` for domains known to serve https).
- **Auth.** The batch server never sees the user database. It asks Django to verify a
  crawler's key through a server-to-server endpoint, and caches the answer for 10 minutes.
- **Rollout.** Batch mode is opt-in in the crawler at first, then becomes the default.
  Direct `POST /results` keeps working throughout, so nothing breaks while volunteers
  upgrade.

The crawler-side bloom bug (point 2 in the third comment) is a separate fix and does not
wait for this plan.

## PR 1: Server-to-server endpoint to verify crawler keys
**Estimated added lines:** ~150
**Files:** mwmbl/crawler/app.py, mwmbl/crawler/batch.py, mwmbl/settings_common.py, test/test_batch_server_auth.py

Add `POST /api/v1/crawler/keys/verify`. Only a caller with the `BATCH_SERVER_KEY` setting
(an env var, sent in a header) may use it. It takes a crawler's key and returns
`{user_id, username}`, or 401. Reuse `_get_crawl_api_key`.

- An unknown key, a key without crawl scope, or a missing service key gets 401.
- A valid key returns the owner's id and username.

## PR 2: Batch server crate, store and auth
**Estimated added lines:** ~450
**Files:** rust/batch_server/{Cargo.toml,src/main.rs,src/lib.rs,src/api.rs,src/store.rs,src/auth.rs}, Makefile, rust/README.md

Create a new axum crate, modelled on `rust/index_server`. It has a clap config (database
path, Django URL, service key, listen address), a `GET /v1/health`, SQLite schema
migrations, and an auth extractor. The extractor checks `X-API-Key` against PR 1's endpoint
and caches answers in memory with a TTL. Add the crate to `make rust-core`. It follows
`rust/AGENTS.md`.

- The crate passes clippy with the lint block. Its tests run in `make rust-core`.
- A request with a key Django rejects gets 401. A cached key makes no second call.

## PR 3: Frontier, domain leases and batch handout
**Estimated added lines:** ~480
**Files:** rust/batch_server/src/{frontier.rs,batches.rs,api.rs,main.rs}, tests

Add a `frontier` table (url, domain, priority, source, next_crawl_at) and a `domains` table
(rate, next_lease_at). `POST /v1/batches` picks domains whose lease is due and takes their
best URLs, with at most `MAX_URLS_PER_DOMAIN_PER_BATCH` from each. It records the batch and
its URLs with a deadline and advances each domain's lease. Add the subcommands
`load-urls <file> [--priority]` and `set-domain-rate <domain> <seconds>`.

- A domain is never handed out faster than its rate, across any number of crawlers.
- A loaded URL list is handed out in full over time. A long URL is not starved, because
  priority comes from the source, not from 1/len(url).
- A URL that is out in an open batch is not handed out again, except as a sample (PR 7).

## PR 4: Results intake and coverage tracking
**Estimated added lines:** ~450
**Files:** rust/batch_server/src/{results.rs,batches.rs,api.rs,sweeper.rs}, tests

Add `POST /v1/batches/{id}/results`. Only the batch's owner may post to it. Match each
result to the batch by `requested_url`, and record what happened to each URL: crawled,
error, or missing. A crawled URL gets `last_crawled` and its next crawl comes 32 days later
in the frontier. Add a sweeper that puts the URLs of expired batches back in the frontier,
with backoff. Count off-batch and missing URLs per user, and expose the counts at an
authenticated `GET /v1/stats`.

- Results for URLs the batch did not contain are dropped and counted.
- An expired batch's unreturned URLs are handed out again. A batch posted twice is
  accepted once.

## PR 5: Link intake
**Estimated added lines:** ~350
**Files:** rust/batch_server/src/{links.rs,canonical.rs,results.rs}, tests

Results carry `links`. Canonicalise them and drop the domains `mwmbl_core`'s blacklist
providers block. Screen them with the in-memory bloom filter of known URLs, which is
rebuilt from SQLite at start, and insert the new ones into the frontier. Cap how many links
one page may add per domain.

- A link that is already in the frontier or crawled causes no SQLite write.
- `http://x/a` and `https://x/a#b` become one frontier row on an https domain.
- Blacklisted domains never enter the frontier.

## PR 6: Django endpoint for forwarded results
**Estimated added lines:** ~350
**Files:** mwmbl/crawler/app.py, mwmbl/crawler/batch.py, mwmbl/crawler/agreement.py, test/test_forwarded_results.py

Add `POST /api/v1/crawler/forwarded-results`, which needs `BATCH_SERVER_KEY`. Its body
groups documents by `user_id`, with each group's device name and crawler version, and
carries the batch server's agreements. Split `post_results`, so the per-user part (device,
stats, bucket upload) and the indexing share one helper. Record the agreements in
`CrawlerAgreement` with a source flag, so they can be told apart from index-time ones. A 503
from the index is passed through, so the batch server retries.

- A forwarded batch is indexed and uploaded once, credited to each crawling user.
- Without the service key it gets 401.

## PR 7: Agreement sampling
**Estimated added lines:** ~450
**Files:** rust/batch_server/src/{sampling.rs,batches.rs,results.rs,store.rs}, tests

When a batch is built, mark a random `SAMPLE_RATE` of its URLs as sampled. Put each sampled
URL into a batch for a second user, never one of the same user's other devices. Hold
sampled results in a `copies` table. Once all copies are in, score them with
`mwmbl_core::agreement`. If they agree, choose one. If not, give the URL to a third user
and take the majority. A copy that times out, or a split with no majority, is recorded and
not forwarded.

- The response doesn't tell a crawler which of its URLs are sampled.
- Two copies from one user never count as agreement.
- Exactly one copy of a sampled URL goes to the outbox.

## PR 8: Outbox and forwarder
**Estimated added lines:** ~300
**Files:** rust/batch_server/src/{outbox.rs,main.rs}, tests

Accepted pages, sampled and unsampled, go into a SQLite `outbox`. A background task sends
them to PR 6's endpoint in groups of up to 500, or every 10 s. It backs off exponentially on
503 or a network error, and deletes rows only after a 200.

- A restart loses nothing that was in the outbox.
- When the index is down, the outbox grows and drains afterwards. A stub server tests this.

## PR 9: Crawler batch mode
**Estimated added lines:** ~450
**Files:** rust/crawler/src/{batch_client.rs,crawler.rs,batch.rs,main.rs}, rust/crawler/fixtures/, rust/crawler/Cargo.toml, test/test_rust_crawler_contract.py

Add `--batch-server <url>` (`MWMBL_BATCH_SERVER`). When it is set, the crawler fetches
batches in place of its local `SharedURLQueue`. It crawls them through the existing
`crawl` with its robots cache and delays, and posts results, errors and links to the batch.
While the batch server can't be reached, it logs the failure and retries with backoff. It
does not fall back to its own queue. Add contract fixtures for both sides, and raise the
crawler's minor version.

- With the flag unset, the crawler behaves as it does now.
- With it set, the crawler crawls only URLs it was handed, and its results arrive in the
  shape the batch server accepts.

## PR 10: Deploy to the crawl box
**Estimated added lines:** ~250
**Files:** Dockerfile.batch-server, docker-compose-batch-server.yml, .github/workflows/deploy-batch-server.yml, deploy/batch-server/README.md

Build a Docker image and a compose file that runs the batch server with a volume for the
SQLite file, behind Caddy at `batches.mwmbl.org`. Take a nightly `sqlite3 .backup` to the
bucket. Add a deploy workflow on changes to `rust/batch_server`, and a runbook that covers
loading the Wikipedia article list and setting domain rates.

- A fresh box comes up from the runbook alone.
- A health check gates the deploy.

## PR 11: Batch mode by default
**Estimated added lines:** ~100
**Files:** rust/crawler/src/main.rs, rust/crawler/Cargo.toml, rust/crawler/README.md, mwmbl/crawler/README.md, docs/plans/issue-810-batch-server.md

Make `https://batches.mwmbl.org` the crawler's default batch server, document the new flow,
and delete this plan. Restricting direct `POST /results` to trusted keys is left as a
follow-up, once agreement data shows batch mode works.

- New crawlers use batch mode with no configuration.
- This file is deleted. Closes #810.
