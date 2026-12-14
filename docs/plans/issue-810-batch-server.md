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
3. The batch server drops results for URLs the batch did not contain. It forwards the rest
   to the main API's existing `POST /api/v1/crawler/results`, with the crawler's own key,
   and does so before answering the crawler, so a 503 from the index reaches the crawler as
   now. It logs what happened to each URL in the batch. URLs not returned by the deadline
   go back in the frontier.
4. A random 5% of URLs also go into a batch for a second, different user. The crawlers
   can't tell which ones. The index already merges copies of a URL and records a
   `CrawlerAgreement` when a copy comes from another user, so nothing new is needed to
   track agreement or to deduplicate.

**State: memory and plain files, no database**

| What | Where | After a restart |
|---|---|---|
| Frontier | In-memory per-domain priority queues, capped by `MAX_FRONTIER_URLS` | Refills from crawlers' links and the seeds |
| URL lists (Wikipedia articles, sitemaps) | Files of one URL per line, rebuilt weekly from `sources.json`, read a chunk at a time, with a saved position | Carry on from the saved position |
| Crawl state | `BloomDatabase`, recording only crawled URLs, snapshotted to file | Reloads from the snapshot |
| Open batches | A map of batch id to user, URLs and deadline | Lost: their URLs are handed out again later |
| Batch outcomes | An append-only JSONL log, one line per batch | Nothing to restore |
| Domain delays | A JSON file | Read at startup |

Memory comes to about 1.4 GB for the bloom filters plus a few hundred MB for the frontier.
Losing state on a restart costs at most some URLs crawled twice.

**Other decisions**

- **Politeness.** Each domain has one rate, shared by all crawlers: one fetch every 5 s by
  default, set per domain for big sites. The crawler still obeys robots.txt.
- **Canonical URLs.** The server canonicalises URLs as it takes them in: lowercase host, no
  fragment, no default port.
- **No Django changes.** The batch server checks keys with the existing
  `GET /api/v1/platform/user` and caches the answer. It forwards results with the
  crawler's key, so `/results` keeps enforcing crawl scope, the minimum version, the
  blacklist, stats, devices and the bucket upload.
- **Rollout.** Batch mode is opt-in in the crawler at first, then becomes the default.
  Direct `POST /results` keeps working throughout.

## PR 1: Move BloomDatabase to mwmbl_core and record only crawled URLs
**Estimated added lines:** ~350
**Files:** rust/mwmbl_core/src/{bloomdb.rs,lib.rs}, rust/crawler/src/{bloomdb.rs,url_queue.rs,crawler.rs}, rust/crawler/Cargo.toml

Move `BloomDatabase` from the crawler to `mwmbl_core`, so the batch server can share it,
and fix two things on the way:

- `update_found_urls` adds only URLs that were crawled to the month's filter. A link that
  was merely seen is no longer taken for one crawled this month (point 2 of the issue's
  third comment).
- The snapshot is written straight to the file, not built in memory first, which removes
  the 2.8 GB peak.

This changes the crawler's behaviour, so raise its patch version.

- A URL that was seen as a link but never crawled is still handed out.
- A test checks that a snapshot reloads to the same filter.

## PR 2: Batch server crate and auth
**Estimated added lines:** ~300
**Files:** rust/batch_server/{Cargo.toml,src/main.rs,src/lib.rs,src/api.rs,src/auth.rs}, Makefile, rust/README.md

Create a new axum crate, modelled on `rust/index_server`. It has a clap config (data
directory, main API URL, listen address) and a `GET /v1/health`. Its auth extractor checks
`X-API-Key` against `GET /api/v1/platform/user` and caches the user's id for 10 minutes.
Add the crate to `make rust-core`. It follows `rust/AGENTS.md`.

- The crate passes clippy with the lint block. Its tests run in `make rust-core`.
- A key the main API rejects gets 401. A cached key makes no second call.

## PR 3: Frontier, domain delays and batch handout
**Estimated added lines:** ~450
**Files:** rust/batch_server/src/{frontier.rs,batches.rs,api.rs,main.rs}, tests

The frontier keeps a priority queue of URLs per domain, and a queue of domains ordered by
when each may next be fetched. Delays come from `domain-delays.json`; other domains use 5 s.
`POST /v1/batches` takes up to 100 URLs from domains that are due, at most
`MAX_URLS_PER_DOMAIN_PER_BATCH` from each, and moves each domain's next fetch on. It skips
URLs the bloom filter says were crawled within 32 days. It keeps the batch, its user and its
deadline in an in-memory map. When the frontier is past `MAX_FRONTIER_URLS`, it evicts its
lowest-priority URLs. On an empty start, it is seeded from the curated and top domains.

- A domain is never handed out faster than its rate, across any number of crawlers.
- A URL in an open batch is not handed out again before its deadline.
- The frontier stays under its cap.

## PR 4: URL lists from files
**Estimated added lines:** ~200
**Files:** rust/batch_server/src/{lists.rs,frontier.rs,main.rs}, tests

Each file in `lists/` holds one URL per line. When a domain's queue runs low, the frontier
reads the next chunk of that domain's list into it. Each list's position is saved every
minute to `<name>.pos`. PR 9 fills `lists/`; until then, tests use fixtures.

- A list is handed out in full over time, long URLs included, without ever being held in
  memory whole.
- After a restart, reading resumes from the saved position.

## PR 5: Results intake, forwarding and the outcome log
**Estimated added lines:** ~400
**Files:** rust/batch_server/src/{results.rs,forward.rs,outcomes.rs,batches.rs,api.rs}, tests

Add `POST /v1/batches/{id}/results`. Only the user the batch was given to may post to it.
Keep the results whose `requested_url` is in the batch, forward them to
`/api/v1/crawler/results` with the crawler's key, and pass its status back. After a
success, mark the crawled URLs in the bloom filter, close the batch, and append a line to
`outcomes.jsonl`: batch id, user, URLs handed out, returned, errored, missing and
off-batch. A periodic task requeues the URLs of expired batches, and logs those batches as
expired.

- Results for URLs not in the batch never reach the index, and are counted in the log.
- A 503 from the main API leaves the batch open and reaches the crawler as a 503.
- An expired batch's URLs are handed out again.

## PR 6: Link intake
**Estimated added lines:** ~250
**Files:** rust/batch_server/src/{links.rs,canonical.rs,results.rs}, tests

Canonicalise the posted links, and drop those on domains that `mwmbl_core`'s blacklist
providers block or that the bloom filter says were crawled recently. Cap how many links one
page adds per domain, and add the rest to the frontier.

- `http://x/a/` and `http://X/a/#b` become one frontier entry.
- Blacklisted domains never enter the frontier.

## PR 7: Agreement sampling
**Estimated added lines:** ~150
**Files:** rust/batch_server/src/{sampling.rs,batches.rs}, tests

When a URL is handed out, mark it as sampled with probability `SAMPLE_RATE` (0.05), and
queue it for one more batch, which must go to a different user. The index then records
agreement as it does now.

- A sampled URL goes to exactly two different users.
- The batch response doesn't show which URLs are sampled.

## PR 8: Crawler batch mode
**Estimated added lines:** ~450
**Files:** rust/crawler/src/{batch_client.rs,crawler.rs,batch.rs,main.rs}, rust/crawler/fixtures/, rust/crawler/Cargo.toml

Add `--batch-server <url>` (`MWMBL_BATCH_SERVER`). When it is set, the crawler fetches
batches in place of its local `SharedURLQueue`. It crawls them through the existing
`crawl`, with its robots cache and delays, and posts each batch's results, with
`requested_url` and links, back to that batch. While the batch server can't be reached, it
logs the failure and retries with backoff. Add a contract fixture, and raise the crawler's
minor version.

- With the flag unset, the crawler behaves as it does now.
- With it set, the crawler crawls only URLs it was handed.

## PR 9: Refresh URL lists automatically
**Estimated added lines:** ~350
**Files:** rust/batch_server/src/{sources.rs,main.rs}, deploy/batch-server/sources.json, tests

Add a `refresh-lists` subcommand. It reads `sources.json`, builds each list, and moves it
into `lists/` atomically. Each source has a name, a domain and a kind:

- `wikipedia-titles`: the `all-titles-in-ns0` dump for one wiki
  (`https://dumps.wikimedia.org/enwiki/latest/`), turned into article URLs.
- `sitemap`: a sitemap or sitemap index, followed to its URLs, for sites like docs.rs and
  learn.microsoft.com.

A new version of a list starts again from the top; the bloom filter skips what was crawled
within 32 days. Start with en.wikipedia.org. The dump includes redirects, so measure how
many fetches they waste before choosing a list that leaves them out.

- A source that fails to download leaves its previous list in place, and the command exits
  non-zero.
- A test builds both kinds from local fixtures.

## PR 10: Deploy the crawl box with Ansible
**Estimated added lines:** ~300
**Files:** deploy/batch-server/{playbook.yml,inventory.yml,domain-delays.json,Caddyfile,docker-compose.yml,README.md}, Dockerfile.batch-server, .github/workflows/deploy-batch-server.yml, scripts/batch_outcomes.py

Write one idempotent playbook that sets up the box from scratch: Docker, Caddy with TLS for
`batches.mwmbl.org`, the firewall, the data directory, `domain-delays.json` and
`sources.json`. It also installs two systemd timers, one that runs `refresh-lists` weekly
and one that restarts the server if its health check fails. It pulls the image by commit
SHA and restarts the container. CI builds the image, and the deploy workflow runs the
playbook on every change to `rust/batch_server` or `deploy/batch-server`, so the box's
configuration lives in git. The first deploy also runs `refresh-lists`. Add a script that
summarises `outcomes.jsonl` into coverage per domain and missing and off-batch rates per
user.

- Running the playbook against a fresh box leaves it serving batches with the lists loaded,
  with no manual steps.
- A second run changes nothing.
- A health check gates the deploy.

## PR 11: Batch mode by default
**Estimated added lines:** ~80
**Files:** rust/crawler/src/main.rs, rust/crawler/Cargo.toml, rust/crawler/README.md, mwmbl/crawler/README.md, docs/plans/issue-810-batch-server.md

Make `https://batches.mwmbl.org` the crawler's default batch server, document the flow,
and delete this plan.

- New crawlers use batch mode with no configuration.
- This file is deleted. Closes #810.
