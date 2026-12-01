"""What a query costs the tantivy index: disk reads and latency, cold and warm, and its size.

Each query runs alone in a fresh `index-tool retrieve` process, with the index evicted from
the page cache first, in its own systemd scope, whose cgroup io.stat counts its reads and
no one else's: the measurement is unaffected by anything else on the disk. It runs twice:

- `--output scores` reads the term dictionaries, postings and field norms, but no document;
- `--output urls` also reads each of the top K documents from the doc store.

The postings' reads are the first run's, less what opening the index costs (measured with
no queries), and the doc store's are the difference between the two runs. The bytes read,
split by file type, come from the page cache afterwards (`fincore`). A read is a cgroup
read I/O, the unit an IOPS cap counts, so one I/O may cover more than 4 KB of readahead.
Cold latency is the second run's; warm latency is a second pass over every query in one
process, at --warm-depth.

--resident keeps some kinds of file in memory, as a server that locked or warmed them at
open would: they are read in, outside the measured cgroup, after each eviction.

The report also gives the index's size by kind of file, and in proportion at --project-docs.

    uv run python scripts/index_read_cost.py INDEX queries.jsonl --depths 10 100 1000 --sample 30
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
# tantivy's files by extension: term dictionary, postings, positions, field norms, fast
# fields, doc store.
COMPONENTS = ("term", "idx", "pos", "fieldnorm", "fast", "store")
PRODUCTION_DOCS = 792_000_000
READ_CHUNK_BYTES = 16 * 1024 * 1024


def parse_io_stat(text: str, device: str) -> int:
    """The read I/Os io.stat records for device, 0 if it did none."""
    for line in text.splitlines():
        fields = line.split()
        if fields and fields[0] == device:
            return int(dict(field.split("=") for field in fields[1:])["rios"])
    return 0


def component_files(index: Path, components) -> list[Path]:
    return [path for path in index.iterdir() if path.suffix.lstrip(".") in components]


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


def make_cold(args) -> None:
    """Evict the index, then read back the files kept resident."""
    evict_from_page_cache(args.index)
    for path in component_files(args.index, args.resident):
        with open(path, "rb") as file:
            while file.read(READ_CHUNK_BYTES):
                pass


def retrieve_command(args, queries_file: Path, depth: int, output: str) -> list[str]:
    command = [str(args.index_tool), "retrieve", str(args.index), str(queries_file)]
    command += [f"--limit={depth}", f"--output={output}", "--threads=1"]
    return command + (["--random-reads"] if args.random_reads else [])


def cold_run(args, queries_file: Path, depth: int, output: str, device: str) -> tuple[int, Counter, list[float]]:
    """Read I/Os, cached bytes and each query's milliseconds for one cold run of index-tool retrieve."""
    make_cold(args)
    with tempfile.TemporaryDirectory() as scratch:
        stat_path, results_path = Path(scratch) / "io.stat", Path(scratch) / "results.jsonl"
        # The scope's cgroup goes when its process exits, so the shell reads io.stat first.
        script = 'cg=$(cut -d: -f3 /proc/self/cgroup); "$@" > "$OUT" && cat "/sys/fs/cgroup$cg/io.stat" > "$STAT"'
        scope = ["systemd-run", "--user", "--scope", "--quiet", "-p", "IOAccounting=yes"]
        scope += [f"--setenv=STAT={stat_path}", f"--setenv=OUT={results_path}"]
        command = retrieve_command(args, queries_file, depth, output)
        subprocess.run([*scope, "sh", "-c", script, "sh", *command], check=True)
        reads = parse_io_stat(stat_path.read_text(), device)
        elapsed = [json.loads(line)["elapsed_ms"] for line in open(results_path)]
    return reads, cached_bytes(args.index), elapsed


def measure_cold(args, queries: list[dict], device: str) -> list[dict]:
    with tempfile.TemporaryDirectory() as scratch:
        no_queries = Path(scratch) / "none.jsonl"
        no_queries.write_text("")
        opens = [cold_run(args, no_queries, 1, "scores", device) for _ in range(OPEN_RUNS)]
        open_reads = np.mean([reads for reads, _, _ in opens])
        open_bytes = {component: np.mean([cached[component] for _, cached, _ in opens]) for component in COMPONENTS}
        rows = []
        for depth in args.depths:
            postings, doc_store, latencies, megabytes = [], [], [], Counter()
            for query in queries:
                query_file = Path(scratch) / "query.jsonl"
                query_file.write_text(json.dumps(query) + "\n")
                scores_reads, _, _ = cold_run(args, query_file, depth, "scores", device)
                full_reads, cached, elapsed = cold_run(args, query_file, depth, "urls", device)
                postings.append(scores_reads - open_reads)
                doc_store.append(full_reads - scores_reads)
                latencies += elapsed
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
                    "cold_ms": [float(value) for value in np.percentile(latencies, [50, 95])],
                    "megabytes": dict(megabytes),
                    "open_reads": float(open_reads),
                }
            )
    return rows


def measure_warm(args, queries: list[dict]) -> list[float]:
    """p50 and p95 milliseconds of a second pass over every query, in one process."""
    with tempfile.TemporaryDirectory() as scratch:
        queries_file = Path(scratch) / "twice.jsonl"
        queries_file.write_text("".join(json.dumps(query) + "\n" for query in queries * 2))
        output = subprocess.run(
            retrieve_command(args, queries_file, args.warm_depth, "urls"), capture_output=True, text=True, check=True
        ).stdout
    elapsed = [json.loads(line)["elapsed_ms"] for line in output.split("\n") if line]
    second_pass = elapsed[len(queries) :]
    return [float(value) for value in np.percentile(second_pass, [50, 95])]


def index_size(index: Path) -> tuple[int, Counter]:
    """The index's live documents, and its bytes by kind of file."""
    meta = json.loads((index / "meta.json").read_text())
    documents = sum(
        segment["max_doc"] - (segment["deletes"] or {}).get("num_deleted_docs", 0) for segment in meta["segments"]
    )
    sizes: Counter = Counter()
    for path in index.iterdir():
        sizes[path.suffix.lstrip(".")] += path.stat().st_size
    return documents, sizes


def print_report(report: dict) -> None:
    documents, sizes, scale = report["documents"], report["sizes"], report["project_docs"] / report["documents"]
    print(f"{documents:,} documents in {report['segments']} segments\n")
    print("| | " + " | ".join(COMPONENTS) + " | total |")
    print("|---" * (len(COMPONENTS) + 2) + "|")
    total = sum(sizes.values())
    print("| GB | " + " | ".join(f"{sizes.get(c, 0) / 1e9:.2f}" for c in COMPONENTS) + f" | {total / 1e9:.2f} |")
    print(
        f"| GB at {report['project_docs'] / 1e6:.0f}M docs | "
        + " | ".join(f"{sizes.get(c, 0) * scale / 1e9:.0f}" for c in COMPONENTS)
        + f" | {total * scale / 1e9:.0f} |"
    )
    rows = report["cold"]
    resident = f", with {' and '.join(report['resident'])} resident" if report["resident"] else ""
    print(
        f"\nRead I/Os per cold query{resident}, mean over {report['sample']} queries; opening the index "
        f"costs {rows[0]['open_reads']:.0f}, not counted\n"
    )
    print(
        "| K | postings | doc store | total | total p95 | cold p50/p95 ms | "
        + " | ".join(f"{c} MB" for c in COMPONENTS)
        + " |"
    )
    print("|---" * (6 + len(COMPONENTS)) + "|")
    for row in rows:
        read = " | ".join(f"{row['megabytes'][component]:.2f}" for component in COMPONENTS)
        print(
            f"| {row['depth']} | {row['postings']:.1f} | {row['doc_store']:.1f} | {row['total']:.1f} "
            f"| {row['total_p95']:.0f} | {row['cold_ms'][0]:.1f} / {row['cold_ms'][1]:.1f} | {read} |"
        )
    warm = report["warm_ms"]
    print(f"\nWarm p50/p95 at K={report['warm_depth']}, all queries: {warm[0]:.2f} / {warm[1]:.2f} ms")


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("index", type=Path)
    parser.add_argument("queries", type=Path)
    parser.add_argument("--index-tool", type=Path, default=INDEX_TOOL)
    parser.add_argument("--depths", type=int, nargs="+", default=[10, 100, 1000])
    parser.add_argument("--sample", type=int, default=30, help="queries to measure cold")
    parser.add_argument("--random-reads", action="store_true", help="map the index without readahead")
    parser.add_argument("--resident", nargs="+", choices=COMPONENTS, default=[], help="kinds of file kept in memory")
    parser.add_argument("--warm-depth", type=int, default=100)
    parser.add_argument("--project-docs", type=int, default=PRODUCTION_DOCS)
    parser.add_argument("--json-out", type=Path)
    args = parser.parse_args()

    queries = [json.loads(line) for line in args.queries.read_text().splitlines()]
    sample = random.Random(0).sample(queries, min(args.sample, len(queries)))
    device = device_number(whole_disk(args.index))
    documents, sizes = index_size(args.index)
    report = {
        "documents": documents,
        "segments": len(json.loads((args.index / "meta.json").read_text())["segments"]),
        "sizes": dict(sizes),
        "project_docs": args.project_docs,
        "sample": len(sample),
        "resident": args.resident,
        "random_reads": args.random_reads,
        "cold": measure_cold(args, sample, device),
        "warm_depth": args.warm_depth,
        "warm_ms": measure_warm(args, queries),
    }
    print_report(report)
    if args.json_out:
        args.json_out.write_text(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
