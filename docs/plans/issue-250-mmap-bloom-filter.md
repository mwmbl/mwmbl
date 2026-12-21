# Issue #250: A fixed-size, memory-mapped bloom filter for the crawler

The crawler's `BloomDatabase` (`rust/crawler/src/bloomdb.rs`) keeps one
`probabilistic_collections::ScalableBloomFilter` in memory. It records every URL seen
(`YYYY-M::url`) and every trusted-domain link (`Group::domain`). It starts at 2^29 bits
and doubles, so it reaches about 2 GiB of RAM before `size >= BLOOM_FILTER_MAX_SIZE`
clears it, and every five minutes it serialises the whole thing with `postcard`. That is
up to 2 GiB written per save, and the write doesn't truncate the file. A clear forgets
everything at once, so the frontier refills with URLs it crawled the day before.
pybloomfiltermmap3 avoids all three problems: the bit array is an `mmap`ed file, the
kernel pages it in and out, and saving is an `msync`. Python no longer uses it (its last
caller, `URLDatabase`, was deleted in 83c91d61), so the port is a Rust library for the
crawler.

When this is finished, `mwmbl_core::bloom` provides `MmapBloomFilter`: a fixed-capacity
filter in one file, sized from (capacity, false-positive rate) when it's created, never
grown. The crawler keeps two of them in `~/.mwmbl/crawl-bloom-v3/`, one for URLs seen and
one for domain links, each with its own size and error rate, both covering the current
calendar month. At a month change it starts fresh files and deletes the old ones.
pybloomfiltermmap3 leaves the Python dependencies.

### Design decisions

- **Not file-compatible with pybloomfiltermmap3.** No consumer reads its format: the
  crawler's existing files are `postcard`, and Python has no filters left. The port keeps
  its model (header + bit array in one mmapped file, parameters stored in the header,
  `open` reads them back). It drops pybloomfiltermmap3's random per-filter seeds for
  independent MurmurHash3 hashes. Instead it hashes each key once with 128-bit `xxh3`
  and a **fixed seed**. The seed is fixed so that two filters with the same parameters,
  built on different machines, set the same bits for the same key, and can therefore be
  merged (see "Future: central filter").
- **Blocked layout.** A classic bloom filter of several GB, read on disk, touches k
  random pages per operation. Once the file is larger than the page cache, that is k
  random disk reads per lookup, thousands a second. So the filter is *blocked*: the
  hash's first 64 bits pick one 512-bit block (one cache line, always inside a single
  4 KiB page), and the other 64 bits give the k bit positions inside it, by double
  hashing (`h2 + i·h3 mod 512`). An operation touches one page instead of k. Merging
  still works, because blocks OR together like plain words. Blocking costs a little
  accuracy. Sizing adds about 10% more bits to make up for it, and a test checks the
  measured rate.
- **Sizing.** For n = capacity and p = target error rate: m = ⌈1.1 · −n·ln p / ln²2⌉
  bits, rounded up to a whole block, and k = round(−log₂ p). At p = 1% that is about
  10.5 bits a key and k = 7. At 5% it is 6.9 bits and k = 4.
- **File layout.** A 4096-byte header: magic `MWBLOOM1`, then little-endian `version u32`,
  `num_hashes u32`, `num_bits u64`, `capacity u64`, `error_rate f64`, `period` (the
  month the filter covers, as `year u16, month u8`). Then the blocks, as little-endian
  `u64` words. The page-sized header keeps blocks aligned to cache lines and pages. The
  hash function, its seed, the block size and the key encoding (UTF-8 bytes) are fixed by
  `version`. Changing any of them means a new version. `open` bails if the magic,
  version or file length is wrong. Files are created sparse with `set_len`, so disk use
  grows as blocks are touched.
- **Concurrency.** `memmap2::MmapMut`, behind the `tokio::sync::RwLock` that
  `BloomDatabase` already has: reads share it and inserts take it exclusively. Mapping
  the file is the one `unsafe` block. Its `SAFETY:` comment states the rule that keeps
  it sound: only this process writes the file, so any future sync ORs words in through
  the filter under the write lock and never rewrites the file from outside. Lock-free
  `AtomicU64` words are a later optimisation if the lock shows up in profiles.
- **Durability.** `flush_async()` replaces the five-minute postcard save, and `Drop` calls
  `flush()`. Bits are only ever set, so a crash loses at most some recent inserts. That
  only makes a URL look new again, which is harmless.
- **One month, sized for it.** A filter that passes its capacity keeps accepting inserts
  while its error rate rises. The fill log line (PR 2) shows when to resize, and a new
  size takes effect from the next month's file, because `open` takes its parameters
  from the header. Calendar months also make every machine's files line up for merging.
- **Domain links get their own filter.** A false positive there adds a domain's group
  score, which is only a ranking nudge, so it tolerates a higher error rate. Their key
  count depends on the number of domains, not pages, so it is far smaller.

### Constants

A single crawler is expected to crawl 500M URLs a month. The URL filter records only URLs
that were crawled, and is sized for 10× that, which leaves room for a faster crawler and
for a shared filter later.

| filter | capacity / error | file |
|---|---|---|
| `URL_BLOOM` | 5B keys / 1% | ≈ 6.5 GB |
| `LINK_BLOOM` | 50M keys / 5% | ≈ 43 MB |

Only the current month is kept. On the 1st, history starts empty: a URL crawled on the
31st can be queued again the next day. The previous month's file can be kept read-only
for lookups if that turns out to matter. That doubles disk use for the URL filter.

## PR 1: Memory-mapped bloom filter in mwmbl_core
**Estimated added lines:** ~400
**Files:** rust/mwmbl_core/Cargo.toml, rust/mwmbl_core/Cargo.lock, rust/mwmbl_core/src/lib.rs, rust/mwmbl_core/src/bloom.rs

Add `memmap2` (already in the crawler's lock file) and `xxhash-rust` (feature `xxh3`).
`MmapBloomFilter` ports pybloomfiltermmap3's mmap path and leaves out its in-memory
(`Create_Malloc`) variant and the set operations (`union`, `intersection`,
`copy_template`). Merging comes with the sync work.

- `create(path, capacity, error_rate, period) -> Result<Self>`: sizes, `set_len`s and
  writes the header. It fails if the file exists.
- `open(path) -> Result<Self>`: validates and maps the file.
- `insert(&mut self, key: &[u8]) -> bool` (whether the key was new) and
  `contains(&self, key: &[u8]) -> bool`.
- `approx_len()`: pybloomfiltermmap3's −(m/k)·ln(1 − X/m) from the popcount, for fill
  monitoring. It is a little high on a blocked filter, which is fine for a log line.
  Also `capacity()` and `period()`.
- `flush_async()`, and `flush()` on drop, logging failures with `eprintln!`.
- Indices are `< num_bits` by construction. pybloomfiltermmap3's bounds check
  (`bit > bits`, off by one) has no counterpart.

Tests: no false negatives across reopen. The measured false-positive rate on 100k
inserts at capacity is within 1.5× of the target. `create` refuses an existing path.
`open` rejects a truncated file and a bad magic. `approx_len` is within 10% at half
capacity. Header round-trips. Fixed vectors pin the block and bit indices for two keys,
so a change to the hash, seed or layout fails a test instead of silently breaking
compatibility between machines.

- `make rust-core` passes. The crawler is untouched, but `mwmbl_core` counts as a crawler
  change for `release_check.py`, so raise `rust/crawler/Cargo.toml`'s version or put
  `No functional changes to the crawler.` in the commit.

## PR 2: Crawler uses monthly on-disk filters
**Estimated added lines:** ~280
**Files:** rust/crawler/src/bloomdb.rs, rust/crawler/src/constants.rs, rust/crawler/src/path_creation.rs, rust/crawler/Cargo.toml, rust/crawler/Cargo.lock, rust/crawler/README.md

Replace `BloomDatabase`'s single filter with two `MonthlyBloom`s, one for URLs and one
for links. Each is a `BloomConfig` (capacity, error rate, file prefix) and a `RwLock`
over the current month's filter. The files are `crawl-bloom-v3/urls-2026-12.bloom` and
`crawl-bloom-v3/links-2026-12.bloom`.

- **Startup:** open the current month's file, or create it. Delete any other file in
  the directory, and the old `crawl-bloom-v2` file (up to 2 GB), with a log line. A file
  that fails `open` is logged and replaced, because the crawler should carry on without
  that history.
- **Keys:** URLs become the bare URL, because the file's month replaces the `YYYY-M::`
  prefix. Links stay `Group::domain`.
- **`update_found_urls`:** if the URL is in the filter, set `last_crawled` to the first of
  the month, as today. Then insert it only if it was crawled. Today every URL seen is
  inserted, so a link that was merely seen looks crawled this month and is skipped until
  the next one (#810). `db_times()` goes.
- **`get_domain_score`:** a group counts if the links filter contains it.
- **Background loop** (replaces the postcard save): `flush_async` both filters. At a
  month change, create the new month's files under the write lock, swap them in, then
  delete the old ones. Log `approx_len`/capacity for each, which is the data for
  checking the sizes.
- Remove `probabilistic-collections` and `postcard`, which have no other users, and the
  `BLOOM_FILTER_*` constants. `Drop` for `BloomDatabase` goes, because each filter
  flushes itself.
- Raise the crawler version. Update the README's description of `~/.mwmbl`. It should
  say the URL filter takes up to ~6.5 GB of disk, is read as needed rather than held in
  RAM, and grows as the month goes on.

Tests: keep the three existing ones, changed to the new behaviour. A month change
replaces both files and forgets the previous month. The v2 file is deleted. Inserting a
link never makes a URL look seen, and vice versa. A URL seen as a link but never crawled
is still handed out. Use small capacities through
`BloomConfig`, with the constants as the production values. Tests inject the current
month, rather than reading the clock, so the month change can be tested.

- Crawler RSS no longer climbs towards 2 GiB. Disk use in `crawl-bloom-v3` stays within
  the table above.

## PR 3: Drop pybloomfiltermmap3 from the Python project
**Estimated added lines:** ~5
**Files:** pyproject.toml, uv.lock, mwmbl/settings_dev.py, mwmbl/settings_prod.py, mwmbl/settings_compose.py, mwmbl/settings_test.py

Nothing imports `pybloomfilter`. Remove the dependency, the unused
`DOMAIN_LINKS_BLOOM_FILTER_PATH` setting and its mention in the `ty` comment in
`pyproject.toml`. Delete this plan, `Closes #250`.

- `make check` and `make test` pass.

## Future: central filter (not part of this issue)
Related to #747. This plan keeps a central filter open; it doesn't build one.

- **Merging is OR.** Filters with equal `version`, `num_bits`, `num_hashes` and `period`
  merge by OR-ing their words, and the identical header fields are what make two files
  mergeable. Crawlers upload, the server ORs into its month's file and serves it back,
  and crawlers OR it into theirs through an `or_words` method under the write lock.
- **Sizing.** 5B keys covers about ten crawlers at 500M a month. Past that, the shared
  filter needs a bigger size, and so does every crawler that holds a copy.
- **Send deltas.** Bits only go from 0 to 1, so a sync can send the words changed since
  the last one, zstd-compressed. A filter that is half full barely compresses, so a full
  6.5 GB download should be needed only when a crawler starts mid-month.
- **Trust.** A crawler that uploads all-ones words makes every URL look crawled for
  everyone, which stops crawling for the month. The server must bound a contribution,
  for example by the rate of newly set bits per device against its submitted pages, and
  keep each contributor's delta separable until it is trusted. Raise this in the
  trust-and-safety review of that work.
