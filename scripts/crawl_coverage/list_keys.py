"""List the volunteer objects (results and the older batch type) of each day in a range,
one file of `key<TAB>size` lines per day and type. Resumable: a day already listed is skipped.

The bucket throttles listing to a few requests a second, so a month of busy days takes an hour.

    uv run python -m scripts.crawl_coverage.list_keys DATA_DIR 2026-06-01 2026-12-13
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from scripts.crawl_coverage.bucket import client, list_dates, list_objects

VOLUNTEER_TYPES = ("results", "batch")
THREADS = 64


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("data_dir", type=Path)
    parser.add_argument("start")
    parser.add_argument("end")
    args = parser.parse_args()

    s3 = client(THREADS)
    keys_dir = args.data_dir / "keys"
    keys_dir.mkdir(parents=True, exist_ok=True)
    dates = [date for date in list_dates(s3) if args.start <= date <= args.end]
    jobs = [(date, object_type) for date in dates for object_type in VOLUNTEER_TYPES]

    def list_day(job: tuple[str, str]) -> str:
        date, object_type = job
        path = keys_dir / f"{date}.{object_type}.txt"
        if path.exists():
            return f"{path.name} already listed"
        objects = list_objects(s3, f"1/v1/{date}/{object_type}/")
        partial = path.with_suffix(".tmp")
        partial.write_text("".join(f"{key}\t{size}\n" for key, size in objects))
        partial.rename(path)
        return f"{path.name} {len(objects)}"

    with ThreadPoolExecutor(THREADS) as executor:
        for line in executor.map(list_day, jobs):
            print(line, flush=True)


if __name__ == "__main__":
    main()
