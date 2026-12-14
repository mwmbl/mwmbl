"""Report, for each domain, how much of what the seed crawler fetched had been crawled before,
and how volunteers crawl the domain; then the detail for one domain, and the live-index
check if index_check has been run for it.

    uv run python -m scripts.crawl_coverage.report DATA_DIR en.wikipedia.org github.com ... --detail en.wikipedia.org
"""

import argparse
import json
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

from scripts.crawl_coverage.bucket import SAMPLE_RATE, host, key_timestamp, normalise

DAY = 86400
# A seed fetch this soon after another is the same crawl, not an earlier one.
SAME_CRAWL_SECONDS = 60
# Sampled this many times, a URL was crawled about this many times over the sampling rate.
REPEATED_HITS = 5
MIN_SEED_FETCHES = 50
SUBSAMPLE_RATES = (50, 25, 12, 6, 3)


@dataclass
class SeedFetch:
    normalised: str
    url: str
    key: str
    time: float


@dataclass
class VolunteerCrawl:
    url: str
    time: float
    bucket: int


def load_seed(data_dir: Path, hosts: set[str]) -> list[SeedFetch]:
    documents = [json.loads(line) for line in open(data_dir / "seed.jsonl")]
    return [
        SeedFetch(normalise(document["url"]), document["url"], document["key"], key_timestamp(document["key"]))
        for document in documents
        if host(document["url"]) in hosts
    ]


def load_volunteer(data_dir: Path) -> tuple[dict[str, list[VolunteerCrawl]], set[str]]:
    crawls = defaultdict(list)
    days = set()
    for path in (data_dir / "volunteer").glob("*.tsv"):
        days.add(path.name[:10])
        for line in path.read_text().splitlines():
            normalised, url, key, bucket = line.split("\t")
            crawls[normalised].append(VolunteerCrawl(url, key_timestamp(key), int(bucket)))
    return crawls, days


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("data_dir", type=Path)
    parser.add_argument("hosts", nargs="+")
    parser.add_argument("--detail", required=True)
    parser.add_argument("--window-days", type=int, default=183)
    args = parser.parse_args()

    seed = load_seed(args.data_dir, set(args.hosts))
    volunteer, days = load_volunteer(args.data_dir)
    window = args.window_days * DAY
    seed_times = defaultdict(list)
    for fetch in seed:
        seed_times[fetch.normalised].append(fetch.time)

    def prior_seed(fetch: SeedFetch) -> list[float]:
        return [time for time in seed_times[fetch.normalised] if time < fetch.time - SAME_CRAWL_SECONDS]

    def prior_volunteer(fetch: SeedFetch, rate: int = SAMPLE_RATE) -> list[VolunteerCrawl]:
        crawls = volunteer.get(fetch.normalised, [])
        return [c for c in crawls if fetch.time - window < c.time < fetch.time and c.bucket < rate]

    print(f"Volunteer sample: {min(days)}..{max(days)}, {len(days)} days, {SAMPLE_RATE / 10:.0f}% of objects")
    print(
        f"{'domain':24}{'seed':>6}{'prior seed':>11}{'volunteer':>10}{'never':>7}{'vol/day':>9}{'repeats':>9}{'len vol/seed':>14}"
    )
    fetches_by_host = defaultdict(list)
    for fetch in seed:
        fetches_by_host[host(fetch.url)].append(fetch)
    volunteer_by_host = defaultdict(list)
    for normalised, crawls in volunteer.items():
        volunteer_by_host[host("https://" + normalised)].extend((normalised, crawl) for crawl in crawls)
    for domain in sorted(fetches_by_host, key=lambda domain: -len(fetches_by_host[domain])):
        fetches = fetches_by_host[domain]
        if len(fetches) < MIN_SEED_FETCHES:
            continue
        seen_by_seed = sum(1 for fetch in fetches if prior_seed(fetch))
        seen_by_volunteer = sum(1 for fetch in fetches if not prior_seed(fetch) and prior_volunteer(fetch))
        never = len(fetches) - seen_by_seed - seen_by_volunteer
        crawls = volunteer_by_host[domain]
        hits = Counter(normalised for normalised, _ in crawls)
        repeated_share = sum(count for count in hits.values() if count >= REPEATED_HITS) / max(len(crawls), 1)
        crawls_per_day = len(crawls) * 1000 / SAMPLE_RATE / len(days)
        volunteer_length = statistics.median(len(crawl.url) for _, crawl in crawls) if crawls else 0
        seed_length = statistics.median(len(fetch.url) for fetch in fetches)
        n = len(fetches)
        print(
            f"{domain:24}{n:6}{seen_by_seed / n:11.0%}{seen_by_volunteer / n:10.0%}{never / n:7.0%}"
            f"{crawls_per_day:9.0f}{repeated_share:9.0%}{volunteer_length:8.0f}/{seed_length:.0f}"
        )

    detail = fetches_by_host[args.detail]
    print(f"\n{args.detail}: {len(detail)} seed fetches of {len({f.normalised for f in detail})} distinct pages")
    without_prior_seed = [fetch for fetch in detail if not prior_seed(fetch)]
    for rate in SUBSAMPLE_RATES:
        detected = sum(1 for fetch in without_prior_seed if prior_volunteer(fetch, rate))
        print(f"  sampled at {rate / 10:.1f}%: volunteers seen {detected}/{len(without_prior_seed)}")
    hit_counts = Counter(len(prior_volunteer(fetch)) for fetch in without_prior_seed)
    observed = sum(count for hits, count in hit_counts.items() if hits > 0)
    chao1 = observed + hit_counts[1] ** 2 / (2 * hit_counts[2])
    print(f"  Chao1 estimate of volunteer-crawled: {chao1:.0f}/{len(without_prior_seed)}")
    gaps = sorted(
        (fetch.time - max(prior_seed(fetch) + [c.time for c in prior_volunteer(fetch)])) / DAY
        for fetch in detail
        if prior_seed(fetch) or prior_volunteer(fetch)
    )
    quantiles = {q: round(gaps[int(q * (len(gaps) - 1))], 1) for q in (0.25, 0.5, 0.75, 0.9)}
    print(f"  days since the last earlier crawl, by quantile: {quantiles}")
    crawls = volunteer_by_host[args.detail]
    hits = Counter(normalised for normalised, _ in crawls)
    print(f"  most-crawled by volunteers (sampled hits): {hits.most_common(15)}")

    index_check_path = args.data_dir / f"index_check.{args.detail}.jsonl"
    if index_check_path.exists():
        checks = [json.loads(line) for line in open(index_check_path)]
        outcomes = Counter(
            (check["url"] in check["copies"], any(url != check["url"] for url in check["copies"])) for check in checks
        )
        print(f"  live index, of {len(checks)} sampled seed URLs (exact URL held, other URL form held): {outcomes}")


if __name__ == "__main__":
    main()
