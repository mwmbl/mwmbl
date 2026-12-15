# Issue #810: A central batch server for crawlers

Volunteer crawlers each pick their own URLs, so big sites are crawled shallowly and
repeatedly (Wikipedia, GitHub, docs.rs), and nothing records what was handed out. When this
is finished, a new Rust service, `mwmbl-batch-server`, runs on the crawl box (2 vCPU, 4 GB),
separate from the index box. It hands each crawler batches of URLs from one central
frontier, ranked by the links pointing at them, at a set rate per domain. It remembers what
was crawled for months, so a big site is crawled through instead of round its front pages.
It checks that what comes back is what it handed out, and sends a 5% sample of URLs to two
different users so their agreement can be tracked.

This builds on #250 (plan in #779): `mwmbl_core::bloom::MmapBloomFilter`, with the
crawler recording only the URLs it crawled. Start PR 1 once that is merged.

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
| Frontier | In-memory per-domain queues, capped by `MAX_FRONTIER_URLS` | Refills from crawlers' links and the seeds |
| Crawl record | One `MmapBloomFilter` per month, last `CRAWL_RECORD_MONTHS` (6) kept, crawled URLs only | Reopens the files |
| Link counts | A count-min sketch, saved to a file every few minutes | Reloads from the file |
| Host weights | Common Crawl host ranks, top 1M, a TSV | Read at startup |
| Open batches | A map of batch id to user, URLs and deadline | Lost: their URLs are handed out again later |
| Batch outcomes | An append-only JSONL log, one line per batch | Nothing to restore |
| Domain config | `domains.json`: rate and revisit interval per domain | Read at startup |

Only crawled URLs go in the crawl record: 30–180M a month at today's volumes, about
40–240 MB a month at 1%. With the sketch (128 MB), the host weights (~80 MB) and the
frontier (~1 GB), it fits in 4 GB.

**Other decisions**

- **No URL lists, no frontier on disk, for now.** Links alone, ranked by the sketch, are
  the general mechanism, and GitHub has no list. Inbound links within Wikipedia predict
  which articles search uses: 74% of Wikipedia pages in Google's results for the
  `llm_relabel` queries are in the top 1M of 7.3M articles by inlinks, against 14% by
  chance. But the tail is long (95% needs the top 4M), and an evicted URL with few
  inlinks may not be found again for months. PR 10 measures coverage; a frontier on disk
  comes only if that shows the tail being lost.
- **Politeness.** Each domain has one rate, shared by all crawlers: one fetch every 5 s by
  default. Big sites get their own: en.wikipedia.org starts at 1 fetch/s, about 86k
  pages a day. The crawler still obeys robots.txt.
- **Revisits.** A URL is skipped if the crawl record has it within its domain's revisit
  interval: one month by default, all six for reference sites such as Wikipedia, so a crawl
  of a big site that takes months doesn't start over.
- **Canonical URLs.** The server canonicalises URLs as it takes them in: lowercase host,
  `https`, no fragment, no default port.
- **No Django changes.** The batch server checks keys with the existing
  `GET /api/v1/platform/user` and caches the answer. It forwards results with the
  crawler's key, so `/results` keeps enforcing crawl scope, the minimum version, the
  blacklist, stats, devices and the bucket upload.
- **Rollout.** Batch mode is opt-in in the crawler at first, then becomes the default.
  Direct `POST /results` keeps working throughout, so for now the off-batch check measures
  rather than enforces. Restricting `/results` to the batch server is later work.

## PR 1: Batch server crate and auth
**Estimated added lines:** ~300
**Files:** rust/batch_server/{Cargo.toml,src/main.rs,src/lib.rs,src/api.rs,src/auth.rs}, Makefile, rust/README.md

Create a new axum crate, modelled on `rust/index_server`. It has a clap config (data
directory, main API URL, listen address) and a `GET /v1/health`. Its auth extractor checks
`X-API-Key` against `GET /api/v1/platform/user` and caches the user's id for 10 minutes.
Add the crate to `make rust-core`. It follows `rust/AGENTS.md`.

- The crate passes clippy with the lint block. Its tests run in `make rust-core`.
- A key the main API rejects gets 401. A cached key makes no second call.

## PR 2: Frontier, domain config and batch handout
**Estimated added lines:** ~450
**Files:** rust/batch_server/src/{frontier.rs,domains.rs,batches.rs,api.rs,main.rs}, tests

The frontier keeps a queue of URLs per domain, and a queue of domains ordered by when each
may next be fetched. Rates come from `domains.json`; other domains use 5 s.
`POST /v1/batches` takes up to 100 URLs from domains that are due, at most
`MAX_URLS_PER_DOMAIN_PER_BATCH` from each, and moves each domain's next fetch on. It keeps
the batch, its user and its deadline in an in-memory map. Picking within a domain goes
through one `score` function, first in first out until PR 6. Past `MAX_FRONTIER_URLS`, the
frontier evicts its lowest-scoring URLs. On an empty start, it is seeded from the curated
and top domains.

- A domain is never handed out faster than its rate, across any number of crawlers.
- A URL in an open batch is not handed out again before its deadline.
- The frontier stays under its cap.

## PR 3: Crawl record
**Estimated added lines:** ~200
**Files:** rust/batch_server/src/{crawl_record.rs,domains.rs,frontier.rs,main.rs}, tests

Keep one `MmapBloomFilter` per calendar month in `crawl-record/`, the last
`CRAWL_RECORD_MONTHS` of them, deleting older files at a month change. `crawled_within(url,
months)` checks that many of the newest. `domains.json` gains a revisit interval in months,
default 1. The handout skips a URL crawled within its domain's interval.

- A URL crawled two months ago is skipped on a domain with a six-month interval and handed
  out on one with the default.
- A month change starts a new file and drops the oldest.

## PR 4: Results intake, forwarding and the outcome log
**Estimated added lines:** ~400
**Files:** rust/batch_server/src/{results.rs,forward.rs,outcomes.rs,batches.rs,api.rs}, tests

Add `POST /v1/batches/{id}/results`. Only the user the batch was given to may post to it.
Keep the results whose `requested_url` is in the batch, forward them to
`/api/v1/crawler/results` with the crawler's key, and pass its status back. After a
success, add the crawled URLs to the crawl record, close the batch, and append a line to
`outcomes.jsonl`: batch id, user, URLs handed out, returned, errored, missing and
off-batch. A periodic task requeues the URLs of expired batches, and logs those batches as
expired.

- Results for URLs not in the batch never reach the index, and are counted in the log.
- A 503 from the main API leaves the batch open and reaches the crawler as a 503.
- An expired batch's URLs are handed out again.

## PR 5: Link intake
**Estimated added lines:** ~250
**Files:** rust/batch_server/src/{links.rs,canonical.rs,results.rs}, tests

Canonicalise the posted links, and drop those on domains that `mwmbl_core`'s blacklist
providers block or that the crawl record says were crawled within their domain's interval.
Cap how many links one page adds per domain, and how many new URLs one user adds per hour,
so one key can't fill the frontier and push out what others found. Add the rest to the
frontier.

- `http://x/a/` and `https://X/a/#b` become one frontier entry.
- Blacklisted domains never enter the frontier.
- A user past their hourly cap adds nothing more.

## PR 6: Link-based priority
**Estimated added lines:** ~250
**Files:** rust/batch_server/src/{sketch.rs,host_weights.rs,frontier.rs,links.rs,main.rs}, tests

A count-min sketch (2^24 × 4 saturating `u16`, hashed with `xxh3`) counts weighted links to
each URL. Each link adds the linking host's weight, from Common Crawl's host ranks
(`host_weights.tsv`, top 1M, a floor below that), once per page. The `score` of a URL is
its own host's weight times its count, looked up when picking and evicting, so it never
goes stale. Save the sketch every few minutes and halve it at each month change, so old
links fade. Cap the weight one user adds per hour: crawlers report links unchecked, and a
fake link "from" a highly ranked host would otherwise lift spam.

- A URL linked from many pages is handed out before one linked from a single page.
- A link from a highly ranked host counts for more than one from an unranked host.
- A reloaded sketch gives the same scores.

## PR 7: Agreement sampling
**Estimated added lines:** ~150
**Files:** rust/batch_server/src/{sampling.rs,batches.rs}, tests

When a URL is handed out, mark it as sampled with probability `SAMPLE_RATE` (0.05), and
queue it for one more batch, which must go to a different user. The second copy bypasses
the crawl record, which already has the URL once the first copy comes back. The index then
records agreement as it does now.

- A sampled URL goes to exactly two different users.
- The batch response doesn't show which URLs are sampled.

## PR 8: Deploy the crawl box with Ansible
**Estimated added lines:** ~250
**Files:** deploy/batch-server/{playbook.yml,inventory.yml,domains.json,Caddyfile,docker-compose.yml,README.md}, Dockerfile.batch-server, .github/workflows/deploy-batch-server.yml

Write one idempotent playbook that sets up the box from scratch: Docker, Caddy with TLS for
`batches.mwmbl.org`, the firewall, the data directory and `domains.json`. It downloads the
Common Crawl host ranks for the release named in the inventory and cuts them to the top 1M
as `host_weights.tsv`. It installs a systemd timer that restarts the server if its health
check fails. It pulls the image by commit SHA and restarts the container. CI builds the
image, and the deploy workflow runs the playbook on every change to `rust/batch_server` or
`deploy/batch-server`, so the box's configuration lives in git.

- Running the playbook against a fresh box leaves it serving batches, with no manual steps.
- A second run changes nothing.
- A health check gates the deploy.

## PR 9: Crawler batch mode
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

## PR 10: Coverage and outcome reports
**Estimated added lines:** ~150
**Files:** rust/batch_server/src/{coverage.rs,main.rs}, scripts/batch_outcomes.py, deploy/batch-server/{coverage-samples/,playbook.yml}, tests

Add a `coverage <file>` subcommand: the share of a file's URLs in the crawl record, overall
and by inlink rank band. Check in two samples: the en.wikipedia pages in Google's results
for the `llm_relabel` queries, and 2,000 random articles. Add a script that summarises
`outcomes.jsonl` into coverage per domain and missing and off-batch rates per user. Run
both monthly, from the playbook's timer, into the server's log.

- The report shows whether articles with few inlinks are being reached. If their coverage
  stalls while the top bands rise, that is the evidence for a frontier on disk.

## PR 11: Batch mode by default
**Estimated added lines:** ~80
**Files:** rust/crawler/src/main.rs, rust/crawler/Cargo.toml, rust/crawler/README.md, mwmbl/crawler/README.md, docs/plans/issue-810-batch-server.md

Make `https://batches.mwmbl.org` the crawler's default batch server, document the flow,
and delete this plan.

- New crawlers use batch mode with no configuration.
- This file is deleted. Closes #810.
