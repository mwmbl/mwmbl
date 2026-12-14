"""For a random sample of one domain's seed-crawled URLs, read the live index's pages for
the URL's terms (GET /api/v1/search/page/{n}) and record which copies of the same page,
under any URL string, the index holds now, with their last_crawled.

    uv run python -m scripts.crawl_coverage.index_check DATA_DIR en.wikipedia.org 300
"""

import argparse
import json
import random
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import unquote

import mmh3
import requests

from mwmbl.indexer.index import get_index_tokens, prepare_url_for_tokenizing
from mwmbl.tokenizer import tokenize
from scripts.crawl_coverage.bucket import host, normalise

PAGE_URL = "https://api.mwmbl.org/api/v1/search/page/{}"
# Kept low: this reads the production index, one request per term.
THREADS = 6
URL_INDEX = 1
LAST_CRAWLED_INDEX = 7


def candidate_terms(url: str, title: str, extract: str) -> set[str]:
    # The server files a document under its top terms, which may come from any of these, so
    # this checks them all. A page filed only under other terms is missed.
    title_without_site = title.rsplit(" - ", 1)[0]
    url_tokens = tokenize(prepare_url_for_tokenizing(unquote(url)))
    texts = [tokenize(title), tokenize(title_without_site), url_tokens, tokenize(extract)]
    return set().union(*(get_index_tokens(tokens) for tokens in texts))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("data_dir", type=Path)
    parser.add_argument("domain")
    parser.add_argument("sample_size", type=int)
    parser.add_argument("--num-pages", type=int, default=102_400_000, help="from GET /api/v1/search/dumps")
    args = parser.parse_args()

    documents = [json.loads(line) for line in open(args.data_dir / "seed.jsonl")]
    latest = {}
    for document in sorted(documents, key=lambda document: document["key"]):
        if host(document["url"]) == args.domain:
            latest[document["url"]] = document
    random.seed(1)
    sample = random.sample(sorted(latest), args.sample_size)
    session = requests.Session()

    def copies_in_index(url: str) -> dict:
        document = latest[url]
        copies = {}
        for term in candidate_terms(url, document["title"], document["extract"]):
            page = mmh3.hash(term, signed=False) % args.num_pages
            response = session.get(PAGE_URL.format(page), timeout=30)
            response.raise_for_status()
            for held in response.json():
                if normalise(held[URL_INDEX]) == normalise(url):
                    # Documents stored before last_crawled existed are shorter tuples.
                    last_crawled = held[LAST_CRAWLED_INDEX] if len(held) > LAST_CRAWLED_INDEX else None
                    copies[held[URL_INDEX]] = last_crawled
        return {"url": url, "key": document["key"], "copies": copies}

    output_path = args.data_dir / f"index_check.{args.domain}.jsonl"
    with ThreadPoolExecutor(THREADS) as executor, open(output_path, "w") as output:
        for result in executor.map(copies_in_index, sample):
            output.write(json.dumps(result) + "\n")


if __name__ == "__main__":
    main()
