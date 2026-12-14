"""Fetch a fixed 5% sample of the non-empty volunteer objects listed by list_keys and keep
the crawled URLs of the given hosts: `normalised<TAB>url<TAB>key<TAB>sample_bucket` lines,
one file per listed day and type. Resumable.

    uv run python -m scripts.crawl_coverage.sample_volunteer DATA_DIR en.wikipedia.org github.com ...
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from scripts.crawl_coverage.bucket import (
    MIN_NON_EMPTY_SIZE,
    SAMPLE_RATE,
    client,
    fetch_json,
    host,
    normalise,
    sample_bucket,
)

THREADS = 300


def crawled_urls(submission: dict) -> list[str]:
    # results objects are SubmittedResults; batch objects are the old crawler's HashedBatch,
    # whose items only count as crawled when they were fetched with content.
    results = [result["url"] for result in submission.get("results") or []]
    items = [item["url"] for item in submission.get("items") or [] if item["status"] == 200 and item["content"]]
    return results + items


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("data_dir", type=Path)
    parser.add_argument("hosts", nargs="+")
    args = parser.parse_args()

    s3 = client(THREADS)
    hosts = set(args.hosts)
    sample_dir = args.data_dir / "volunteer"
    sample_dir.mkdir(parents=True, exist_ok=True)

    def sampled_rows(key: str) -> list[str]:
        bucket = sample_bucket(key)
        urls = [url for url in crawled_urls(fetch_json(s3, key)) if host(url) in hosts]
        return [f"{normalise(url)}\t{url}\t{key}\t{bucket}\n" for url in urls]

    with ThreadPoolExecutor(THREADS) as executor:
        for keys_path in sorted((args.data_dir / "keys").glob("*.txt"), reverse=True):
            path = sample_dir / keys_path.name.replace(".txt", ".tsv")
            if path.exists():
                continue
            listed = [line.split("\t") for line in keys_path.read_text().splitlines()]
            keys = [key for key, size in listed if int(size) >= MIN_NON_EMPTY_SIZE and sample_bucket(key) < SAMPLE_RATE]
            rows = [row for rows in executor.map(sampled_rows, keys) for row in rows]
            partial = path.with_suffix(".tmp")
            partial.write_text("".join(rows))
            partial.rename(path)
            print(f"{keys_path.name}: {len(keys)} objects, {len(rows)} rows", flush=True)


if __name__ == "__main__":
    main()
