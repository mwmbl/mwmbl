"""Load test the tantivy index server: replay queries at a fixed rate while writing at crawl rate.

Reads are open-loop: each request is sent at its scheduled time whether or not earlier ones
have answered, and its latency runs from that time, so a server that falls behind shows it
rather than slowing the client down. They are spread over several client processes, since
one Python process can't send 1,500 requests a second. A writer posts synthetic crawl
results to /index throughout, so the server's 30 s commits and its merges happen under load.

Each phase runs at one of --rates, and the queries run on through the stream from phase to
phase rather than starting over, so the page cache sees the stream's long tail. A warm-up
of --warmup-queries comes first. The server has no load shedding, so the ramp stops after
the first phase whose p95 is over --stop-p95-ms or that has errors, rather than letting it
collapse; between phases, the test waits for the server to answer promptly again, which it
does only once the requests it has queued are done.

The queries are either `tantivy_eval queries`' JSON lines (--queries), or a stream drawn
from Google autocomplete suggestions (--stream), as a proxy for real traffic, which mwmbl
doesn't log: seeds are drawn with Zipf weights by their order in the file, and each seed's
suggestions by Google's order, 1/rank.

With --cold, the server is restarted before each phase with the index evicted from the page cache: the files are fadvised out before
the server maps them, which works without root, unlike drop_caches, which leaves mapped
pages resident anyway. --memory-max and --read-iops-max run the server in a systemd scope
whose cgroup caps its memory, page cache included, and its disk reads. Reads are capped
at production's measured IOPS unless --read-iops-max says otherwise.

The server writes to the index, so it runs on a reflinked copy in --work-dir (btrfs or XFS;
the copy fails rather than duplicating the index on other filesystems). Disk reads are the
server's cgroup's own, which the rest of the machine doesn't disturb; they include the
writer's merges.

    uv run python scripts/index_server_load_test.py INDEX --stream devdata/rankeval/queries.csv \\
        --work-dir /big/scratch --rates 50 100 200 300 400 --duration 60 --memory-max 10G
"""

import asyncio
import csv
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from argparse import ArgumentParser
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import numpy as np
import psutil

ROOT_DIR = Path(__file__).parent.parent
INDEX_SERVER = ROOT_DIR / "rust" / "mwmbl_index" / "target" / "release" / "index-server"
REQUEST_TIMEOUT_SECONDS = 10.0
STATUS_POLL_SECONDS = 2.0
MEMORY_SAMPLE_SECONDS = 0.5
# Random 4K reads a second on production's disk: 32 threads of O_DIRECT reads, from Python,
# so a cautious figure.
PRODUCTION_READ_IOPS = 16_800


@dataclass
class ReadResults:
    latencies_ms: list[float] = field(default_factory=list)
    # By kind, such as ReadTimeout or HTTPStatusError: one line per failure would flood the
    # log when the server falls behind.
    errors: Counter = field(default_factory=Counter)
    sent: int = 0


@dataclass
class WriteResults:
    latencies_ms: list[float] = field(default_factory=list)
    errors: int = 0
    documents: int = 0
    commits: int = 0


@dataclass
class MemoryPeaks:
    rss: int = 0
    cgroup: int = 0


async def replay(url: str, bodies: list[dict], rate: float, duration: float, start_at: float) -> ReadResults:
    """Send bodies in turn, rate a second from start_at for duration seconds."""
    results = ReadResults()
    limits = httpx.Limits(max_connections=200, max_keepalive_connections=200)
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS, limits=limits) as client:

        async def send(body: dict, scheduled: float) -> None:
            try:
                response = await client.post(url, json=body)
                response.raise_for_status()
                results.latencies_ms.append((time.time() - scheduled) * 1000)
            except httpx.HTTPError as error:
                results.errors[type(error).__name__] += 1

        tasks = []
        num_requests = int(rate * duration)
        for number in range(num_requests):
            scheduled = start_at + number / rate
            await asyncio.sleep(max(0.0, scheduled - time.time()))
            tasks.append(asyncio.create_task(send(bodies[number % len(bodies)], scheduled)))
            results.sent += 1
        await asyncio.gather(*tasks)
    return results


def run_client(url: str, bodies: list[dict], rate: float, duration: float, start_at: float) -> ReadResults:
    return asyncio.run(replay(url, bodies, rate, duration, start_at))


def crawl_batch(first: int, size: int, words: list[str], url_pool: int) -> list[dict]:
    """Synthetic crawl results. URLs repeat across batches, so writes merge with stored copies."""
    now = int(time.time())
    documents = []
    for number in range(first, first + size):
        title_words = [words[(number * 7 + offset) % len(words)] for offset in range(4)]
        documents.append(
            {
                "url": f"https://load-{number % url_pool}.example.com/{number % 97}",
                "title": " ".join(title_words),
                "extract": " ".join(title_words * 5),
                "user_ids": [1 + number % 5],
                "last_crawled": now,
                "source": None,
            }
        )
    return documents


def write_at_crawl_rate(base_url: str, args, words: list[str], stop: threading.Event) -> WriteResults:
    results = WriteResults()
    interval = args.write_batch / args.write_rate
    next_write = time.time()
    next_status = time.time()
    with httpx.Client(timeout=60.0) as client:
        last_results_time = client.get(f"{base_url}/status").json()["results_time"]
        while not stop.is_set():
            if time.time() >= next_write:
                batch = crawl_batch(results.documents, args.write_batch, words, args.write_url_pool)
                start = time.time()
                try:
                    response = client.post(f"{base_url}/index", json={"documents": batch, "results_time": int(start)})
                    response.raise_for_status()
                    results.latencies_ms.append((time.time() - start) * 1000)
                except httpx.HTTPError as error:
                    results.errors += 1
                    print(f"Write failed: {error!r}", file=sys.stderr)
                results.documents += len(batch)
                next_write += interval
            if time.time() >= next_status:
                results_time = client.get(f"{base_url}/status").json()["results_time"]
                if results_time != last_results_time:
                    results.commits += 1
                last_results_time = results_time
                next_status += STATUS_POLL_SECONDS
            stop.wait(min(next_write, next_status) - time.time())
    return results


def cgroup_directory(pid: int) -> Path:
    cgroup = Path(f"/proc/{pid}/cgroup").read_text().strip().split(":", 2)[2]
    return Path("/sys/fs/cgroup") / cgroup.lstrip("/")


def cgroup_read_ios(cgroup: Path, device: str) -> int:
    """The read I/Os the cgroup has made on device: its own, unlike /proc/diskstats."""
    for line in (cgroup / "io.stat").read_text().splitlines():
        fields = line.split()
        if fields[0] == device:
            return int(dict(field.split("=") for field in fields[1:])["rios"])
    return 0


def sample_memory(pid: int, cgroup: Path, stop: threading.Event, peaks: MemoryPeaks) -> None:
    process = psutil.Process(pid)
    while not stop.is_set():
        peaks.rss = max(peaks.rss, process.memory_info().rss)
        peaks.cgroup = max(peaks.cgroup, int((cgroup / "memory.current").read_text()))
        stop.wait(MEMORY_SAMPLE_SECONDS)


def whole_disk(path: Path) -> str:
    """The name of the disk that holds path, as /dev names it.

    The disk rather than the partition, since cgroup IO limits and statistics are per disk.
    Found through the mount, since btrfs gives files an anonymous device number.
    """
    source = (
        subprocess.run(
            ["findmnt", "--noheadings", "--output", "SOURCE", "--target", str(path)],
            capture_output=True,
            text=True,
            check=True,
        )
        .stdout.strip()
        .split("[")[0]
    )
    parent = subprocess.run(
        ["lsblk", "--nodeps", "--noheadings", "--output", "PKNAME", source], capture_output=True, text=True, check=True
    ).stdout.strip()
    return parent or Path(source).name


def device_number(disk: str) -> str:
    """The disk's MAJOR:MINOR, as io.stat names it."""
    return Path(f"/sys/class/block/{disk}/dev").read_text().strip()


def evict_from_page_cache(directory: Path) -> None:
    """Drop the index's files from the page cache. Pages a process has mapped stay, so the server must be stopped."""
    os.sync()
    for path in directory.iterdir():
        if path.is_file():
            descriptor = os.open(path, os.O_RDONLY)
            os.posix_fadvise(descriptor, 0, 0, os.POSIX_FADV_DONTNEED)
            os.close(descriptor)


def server_command(args, index: Path) -> list[str]:
    command = [str(args.server), str(index), f"--listen=127.0.0.1:{args.port}", f"--threads={args.writer_threads}"]
    command += ["--random-reads"] if args.random_reads else []
    properties = ["-p", "IOAccounting=yes"]
    if args.memory_max:
        properties += ["-p", f"MemoryMax={args.memory_max}", "-p", "MemorySwapMax=0"]
    if args.read_iops_max:
        properties += ["-p", f"IOReadIOPSMax=/dev/{whole_disk(index)} {args.read_iops_max}"]
    return ["systemd-run", "--user", "--scope", "--quiet", *properties, "--", *command]


def start_server(args, index: Path) -> subprocess.Popen:
    server = subprocess.Popen(server_command(args, index))
    deadline = time.time() + 120
    while time.time() < deadline:
        if server.poll() is not None:
            raise RuntimeError(f"The server exited with {server.returncode}")
        try:
            httpx.get(f"http://127.0.0.1:{args.port}/status").raise_for_status()
            return server
        except httpx.TransportError:
            time.sleep(0.2)
    raise TimeoutError("The server didn't start")


def stop_server(server: subprocess.Popen) -> None:
    server.send_signal(signal.SIGTERM)
    server.wait(timeout=300)


def autocomplete_stream(path: Path, size: int, zipf_exponent: float, seed: int = 0) -> list[str]:
    """Queries drawn from Google autocomplete suggestions: a seed by Zipf weight of its order in
    the file, then one of its suggestions by 1/rank in Google's order."""
    suggestions: dict[str, list[str]] = {}
    with open(path) as file:
        for row in csv.DictReader(file):
            suggestions.setdefault(row["query"], []).append(row["suggestion"])
    seeds = list(suggestions)
    seed_weights = 1 / np.arange(1, len(seeds) + 1) ** zipf_exponent
    rng = np.random.default_rng(seed)
    drawn = rng.choice(len(seeds), size=size, p=seed_weights / seed_weights.sum())
    stream = []
    for seed_number in drawn:
        options = suggestions[seeds[seed_number]]
        weights = 1 / np.arange(1, len(options) + 1)
        stream.append(options[rng.choice(len(options), p=weights / weights.sum())])
    return stream


def wait_until_drained(args) -> None:
    """Wait for the server to answer promptly: it queues requests it can't keep up with, and
    /status waits behind them."""
    while True:
        start = time.time()
        httpx.get(f"http://127.0.0.1:{args.port}/status", timeout=600).raise_for_status()
        if time.time() - start < 1.0:
            return


def percentiles(latencies_ms: list[float]) -> str:
    if not latencies_ms:
        return "- / - / -"
    p50, p95, p99 = np.percentile(latencies_ms, [50, 95, 99])
    return f"{p50:.1f} / {p95:.1f} / {p99:.1f}"


def run_phase(
    args, server: subprocess.Popen, bodies: list[dict], words: list[str], rate: float, duration: float
) -> dict:
    base_url = f"http://127.0.0.1:{args.port}"
    cgroup = cgroup_directory(server.pid)
    stop = threading.Event()
    peaks = MemoryPeaks()
    sampler = threading.Thread(target=sample_memory, args=(server.pid, cgroup, stop, peaks))
    writes: list[WriteResults] = []
    writer = threading.Thread(
        target=lambda: writes.append(write_at_crawl_rate(base_url, args, words, stop)),
    )
    device = device_number(whole_disk(args.work_dir))
    reads_before = cgroup_read_ios(cgroup, device)
    sampler.start()
    if args.write_rate > 0:
        writer.start()
    start_at = time.time() + 1.0
    client_rate = rate / args.clients
    with ProcessPoolExecutor(args.clients) as pool:
        futures = [
            pool.submit(
                run_client,
                f"{base_url}/retrieve",
                bodies[client :: args.clients],
                client_rate,
                duration,
                start_at + client / rate,
            )
            for client in range(args.clients)
        ]
        clients = [future.result() for future in futures]
    stop.set()
    sampler.join()
    if args.write_rate > 0:
        writer.join()
    elapsed = time.time() - start_at
    reads = cgroup_read_ios(cgroup, device) - reads_before
    sent = sum(client.sent for client in clients)
    latencies = [latency for client in clients for latency in client.latencies_ms]
    write = writes[0] if writes else WriteResults()
    return {
        "p95_ms": float(np.percentile(latencies, 95)) if latencies else float("inf"),
        "target_rate": rate,
        "achieved_rate": len(latencies) / elapsed,
        "sent": sent,
        "errors": dict(sum((client.errors for client in clients), Counter())),
        "read_ms": percentiles(latencies),
        "write_ms": percentiles(write.latencies_ms),
        "write_errors": write.errors,
        "documents_written": write.documents,
        "commits_seen": write.commits,
        "peak_rss_mb": peaks.rss / 1024**2,
        "peak_cgroup_mb": peaks.cgroup / 1024**2,
        "disk_reads": reads,
        "reads_per_query": reads / sent,
    }


def format_errors(errors: dict[str, int]) -> str:
    return ", ".join(f"{count} {kind}" for kind, count in sorted(errors.items())) or "0"


def print_report(phases: list[dict]) -> None:
    print(
        "| req/s target | achieved | sent | errors | read p50/p95/p99 ms | write p50/p95/p99 ms | write errors "
        "| docs written | commits | peak RSS MB | peak cgroup MB | disk reads | reads/query |"
    )
    print("|---" * 13 + "|")
    for phase in phases:
        print(
            f"| {phase['target_rate']:.0f}{' (warm-up)' if phase['warm_up'] else ''} | {phase['achieved_rate']:.0f} | {phase['sent']} | {format_errors(phase['errors'])} "
            f"| {phase['read_ms']} | {phase['write_ms']} | {phase['write_errors']} | {phase['documents_written']} "
            f"| {phase['commits_seen']} | {phase['peak_rss_mb']:.0f} | {phase['peak_cgroup_mb']:.0f} "
            f"| {phase['disk_reads']} | {phase['reads_per_query']:.1f} |"
        )


def parse_args():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("index", type=Path)
    queries = parser.add_mutually_exclusive_group(required=True)
    queries.add_argument("--queries", type=Path, help="tantivy_eval's queries.jsonl")
    queries.add_argument("--stream", type=Path, help="Google autocomplete suggestions: a CSV of query,suggestion")
    parser.add_argument("--stream-size", type=int, default=120_000)
    parser.add_argument("--zipf-exponent", type=float, default=1.0)
    parser.add_argument("--work-dir", type=Path, required=True, help="where to reflink the index to")
    parser.add_argument("--server", type=Path, default=INDEX_SERVER)
    parser.add_argument("--port", type=int, default=7711)
    parser.add_argument("--rates", type=float, nargs="+", default=[300.0, 900.0, 1500.0], help="requests a second")
    parser.add_argument("--warmup-queries", type=int, default=0)
    parser.add_argument("--warmup-rate", type=float, default=100.0)
    parser.add_argument("--stop-p95-ms", type=float, default=1000.0, help="stop the ramp after a slower phase")
    parser.add_argument("--duration", type=float, default=120.0, help="seconds per phase; commits are every 30")
    parser.add_argument("--clients", type=int, default=4, help="client processes")
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--params", type=json.loads, default={}, help="retrieval weights, e.g. '{\"title_boost\": 2}'")
    parser.add_argument("--write-rate", type=float, default=50.0, help="documents a second; 0 for no writes")
    parser.add_argument("--write-batch", type=int, default=100)
    parser.add_argument("--write-url-pool", type=int, default=20_000, help="distinct hosts the writes cycle through")
    parser.add_argument("--writer-threads", type=int, default=2)
    parser.add_argument("--cold", action="store_true", help="restart the server with a cold page cache each phase")
    parser.add_argument("--memory-max", help="the server's cgroup memory cap, e.g. 8G")
    parser.add_argument(
        "--read-iops-max",
        type=int,
        default=PRODUCTION_READ_IOPS,
        help="the server's cgroup cap on disk reads a second; 0 for none",
    )
    parser.add_argument("--random-reads", action="store_true", help="the server maps the index without readahead")
    parser.add_argument("--json-out", type=Path)
    return parser.parse_args()


def load_queries(args) -> list[list[str]]:
    """Each query's terms."""
    if args.stream:
        return [[query] for query in autocomplete_stream(args.stream, args.stream_size, args.zipf_exponent)]
    return [json.loads(line)["terms"] for line in args.queries.read_text().splitlines()]


def main():
    args = parse_args()
    queries = load_queries(args)
    bodies = [{"terms": terms, "limit": args.limit, **args.params} for terms in queries]
    words = sorted({word for terms in queries for term in terms for word in term.split()})
    index = args.work_dir / "index"
    if index.exists():
        shutil.rmtree(index)
    args.work_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["cp", "-r", "--reflink=always", str(args.index), str(index)], check=True)

    steps = [(args.warmup_rate, args.warmup_queries / args.warmup_rate)] if args.warmup_queries else []
    steps += [(rate, args.duration) for rate in args.rates]
    phases = []
    server = None
    offset = 0
    for number, (rate, duration) in enumerate(steps):
        if server is None or args.cold:
            if server is not None:
                stop_server(server)
            if args.cold:
                evict_from_page_cache(index)
            server = start_server(args, index)
        num_requests = int(rate * duration)
        phase_bodies = [bodies[(offset + step) % len(bodies)] for step in range(num_requests)]
        offset += num_requests
        phase = run_phase(args, server, phase_bodies, words, rate, duration)
        phase["warm_up"] = bool(args.warmup_queries) and number == 0
        print(json.dumps(phase), file=sys.stderr)
        phases.append(phase)
        wait_until_drained(args)
        past_the_knee = phase["p95_ms"] > args.stop_p95_ms or sum(phase["errors"].values()) > 0
        if past_the_knee and not phase["warm_up"]:
            break
    stop_server(server)
    shutil.rmtree(index)
    print_report(phases)
    if args.json_out:
        args.json_out.write_text(json.dumps(phases, indent=2))


if __name__ == "__main__":
    main()
