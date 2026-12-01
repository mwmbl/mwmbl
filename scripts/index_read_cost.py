"""Disk reads per cold query against the tantivy index, split into postings and doc store.

Each query runs alone in a fresh `index-tool retrieve` process, with the index evicted from
the page cache first, in its own systemd scope, whose cgroup io.stat counts its reads and
no one else's: the measurement is unaffected by anything else on the disk. It runs twice:

- `--output scores` reads the term dictionaries, postings and field norms, but no document;
- `--output urls` also reads each of the top K documents from the doc store.

The postings' reads are the first run's, less what opening the index costs (measured with
no queries), and the doc store's are the difference between the two runs. The bytes read,
split by file type, come from the page cache afterwards (`fincore`). A read is a cgroup
read I/O, the unit an IOPS cap counts, so one I/O may cover more than 4 KB of readahead.

    uv run python scripts/index_read_cost.py INDEX queries.jsonl --depths 10 50 100 300 --sample 30
"""

import json
import random
import subprocess
import tempfile
from argparse import ArgumentParser
from collections import Counter
from pathlib import Path

import numpy as np
from index_server_load_test import device_number, evict_from_page_cache, whole_disk

ROOT_DIR = Path(__file__).parent.parent
INDEX_TOOL = ROOT_DIR / "rust" / "mwmbl_index" / "target" / "release" / "index-tool"
OPEN_RUNS = 3
# tantivy's files by extension.
COMPONENTS = ("term", "idx", "pos", "fieldnorm", "fast", "store")


def parse_io_stat(text: str, device: str) -> tuple[int, int]:
    """The read I/Os and bytes io.stat records for device, 0 if it did none."""
    for line in text.splitlines():
        fields = line.split()
        if fields and fields[0] == device:
            stats = dict(field.split("=") for field in fields[1:])
            return int(stats["rios"]), int(stats["rbytes"])
    return 0, 0


def cached_bytes(index: Path) -> Counter:
    """The bytes of each kind of index file in the page cache."""
    output = subprocess.run(
        ["fincore", "--bytes", "--noheadings", "--raw", "--output", "RES,FILE", *map(str, index.iterdir())],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    cached: Counter = Counter()
    for line in output.splitlines():
        resident, path = line.split(maxsplit=1)
        cached[Path(path).suffix.lstrip(".")] += int(resident)
    return cached


def cold_run(args, queries_file: Path, depth: int, output: str, device: str) -> tuple[int, Counter]:
    """Read I/Os and cached bytes for one cold run of index-tool retrieve."""
    evict_from_page_cache(args.index)
    with tempfile.NamedTemporaryFile("r", suffix=".io.stat") as stat_file:
        # The scope's cgroup goes when its process exits, so the shell reads io.stat first.
        script = 'cg=$(cut -d: -f3 /proc/self/cgroup); "$@" > /dev/null && cat "/sys/fs/cgroup$cg/io.stat" > "$STAT"'
        command = [str(args.index_tool), "retrieve", str(args.index), str(queries_file)]
        command += [f"--limit={depth}", f"--output={output}", "--threads=1"]
        command += ["--random-reads"] if args.random_reads else []
        subprocess.run(
            ["systemd-run", "--user", "--scope", "--quiet", "-p", "IOAccounting=yes", f"--setenv=STAT={stat_file.name}"]
            + ["sh", "-c", script, "sh", *command],
            check=True,
        )
        reads, _ = parse_io_stat(Path(stat_file.name).read_text(), device)
    return reads, cached_bytes(args.index)


def measure(args, queries: list[dict], device: str) -> list[dict]:
    with tempfile.TemporaryDirectory() as scratch:
        no_queries = Path(scratch) / "none.jsonl"
        no_queries.write_text("")
        opens = [cold_run(args, no_queries, 1, "scores", device) for _ in range(OPEN_RUNS)]
        open_reads = np.mean([reads for reads, _ in opens])
        open_bytes = {component: np.mean([cached[component] for _, cached in opens]) for component in COMPONENTS}
        rows = []
        for depth in args.depths:
            postings, doc_store, megabytes = [], [], Counter()
            for query in queries:
                query_file = Path(scratch) / "query.jsonl"
                query_file.write_text(json.dumps(query) + "\n")
                scores_reads, _ = cold_run(args, query_file, depth, "scores", device)
                full_reads, cached = cold_run(args, query_file, depth, "urls", device)
                postings.append(scores_reads - open_reads)
                doc_store.append(full_reads - scores_reads)
                for component in COMPONENTS:
                    megabytes[component] += (cached[component] - open_bytes[component]) / 1024**2 / len(queries)
            totals = np.array(postings) + np.array(doc_store)
            rows.append(
                {
                    "depth": depth,
                    "postings": float(np.mean(postings)),
                    "doc_store": float(np.mean(doc_store)),
                    "total": float(totals.mean()),
                    "total_p95": float(np.percentile(totals, 95)),
                    "megabytes": dict(megabytes),
                    "open_reads": float(open_reads),
                }
            )
    return rows


def print_report(rows: list[dict], num_queries: int) -> None:
    print(
        f"Read I/Os per cold query, mean over {num_queries} queries; opening the index costs "
        f"{rows[0]['open_reads']:.0f}, not counted\n"
    )
    print("| K | postings | doc store | total | total p95 | " + " | ".join(f"{c} MB" for c in COMPONENTS) + " |")
    print("|---" * (5 + len(COMPONENTS)) + "|")
    for row in rows:
        sizes = " | ".join(f"{row['megabytes'][component]:.2f}" for component in COMPONENTS)
        print(
            f"| {row['depth']} | {row['postings']:.1f} | {row['doc_store']:.1f} | {row['total']:.1f} "
            f"| {row['total_p95']:.0f} | {sizes} |"
        )


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("index", type=Path)
    parser.add_argument("queries", type=Path)
    parser.add_argument("--index-tool", type=Path, default=INDEX_TOOL)
    parser.add_argument("--depths", type=int, nargs="+", default=[10, 50, 100, 300])
    parser.add_argument("--sample", type=int, default=30, help="queries to measure")
    parser.add_argument("--random-reads", action="store_true", help="map the index without readahead")
    parser.add_argument("--json-out", type=Path)
    args = parser.parse_args()

    queries = [json.loads(line) for line in args.queries.read_text().splitlines()]
    sample = random.Random(0).sample(queries, min(args.sample, len(queries)))
    device = device_number(whole_disk(args.index))
    rows = measure(args, sample, device)
    print_report(rows, len(sample))
    if args.json_out:
        args.json_out.write_text(json.dumps(rows, indent=2))


if __name__ == "__main__":
    main()
