# Crawl coverage

How much of what the seed crawler fetches from a domain had been crawled before, and how
volunteers crawl that domain. Written for mwmbl/mwmbl#810 (we're bad at crawling big domains).

Needs `BACKBLAZE_CRAWL_READONLY_KEY_ID` and `BACKBLAZE_CRAWL_READONLY_KEY`. `DATA` is any
directory outside the repository; the volunteer data is several gigabytes a day, so the
analysis fetches a fixed 5% sample of objects (chosen by a hash of the key) and keeps only
the hosts asked for.

```sh
uv run python -m scripts.crawl_coverage.fetch_seed $DATA
uv run python -m scripts.crawl_coverage.list_keys $DATA 2026-06-01 2026-12-13
uv run python -m scripts.crawl_coverage.sample_volunteer $DATA en.wikipedia.org github.com www.bbc.co.uk
uv run python -m scripts.crawl_coverage.index_check $DATA en.wikipedia.org 300
uv run python -m scripts.crawl_coverage.report $DATA en.wikipedia.org github.com www.bbc.co.uk --detail en.wikipedia.org
```

Listing is the slow step: the bucket throttles it to a few requests a second, and a busy day
holds ~300k objects. Every step but `index_check` and `report` skips what it has already done,
so rerun it if it is interrupted.

Caveats: the bucket does not record which seed fetches the server counted as new; a 5% sample
misses URLs crawled once or twice (the report gives subsampled rates and a Chao1 estimate to
extrapolate from); `index_check` misses a page filed only under terms it does not try.
