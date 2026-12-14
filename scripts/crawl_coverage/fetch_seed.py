"""Download every seed-results object: one JSON line per document the seed crawler indexed.

uv run python -m scripts.crawl_coverage.fetch_seed DATA_DIR
"""

import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from scripts.crawl_coverage.bucket import client, fetch_json, list_dates, list_objects

THREADS = 64


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("data_dir", type=Path)
    args = parser.parse_args()

    s3 = client(THREADS)

    def keys_for(date: str) -> list[str]:
        return [key for key, _ in list_objects(s3, f"1/v1/{date}/seed-results/")]

    def documents(key: str) -> list[dict]:
        return [dict(document, key=key) for document in fetch_json(s3, key)["documents"]]

    with ThreadPoolExecutor(THREADS) as executor:
        keys = [key for keys in executor.map(keys_for, list_dates(s3)) for key in keys]
        print(f"{len(keys)} seed-results objects")
        args.data_dir.mkdir(parents=True, exist_ok=True)
        with open(args.data_dir / "seed.jsonl", "w") as output:
            for docs in executor.map(documents, keys):
                for document in docs:
                    output.write(json.dumps(document) + "\n")


if __name__ == "__main__":
    main()
