"""Cold-cache query latency and disk reads per query. Needs root: drops the page cache before every query.

usage: uv run --with tantivy python scripts/index_benchmark/speed_cold.py OUT   (after speed_warm.py)
"""

import gc
import os
import random
import statistics
import sys
import time

import index_efficiency as ie
import tantivy

from mwmbl.tinysearchengine.indexer import Document, TinyIndex
from mwmbl.tinysearchengine.rank import HeuristicRanker

OUT = sys.argv[1]
judgments = ie.load()[1]
queries = random.Random(0).sample(sorted(judgments), 300)
TANTIVY = f"{OUT}/tantivy-speed"
MWMBL = f"{OUT}/mwmbl-speed.tinysearch"


def drop():
    with open("/proc/sys/vm/drop_caches", "w") as f:
        f.write("3")


def vda():
    for line in open("/proc/diskstats"):
        p = line.split()
        if p[2] == "vda":
            return int(p[3]), int(p[5]) * 512  # reads completed, bytes read


def summary(name, ts, ios):
    ts = sorted(ts)
    print(
        f"{name:34} p50 {statistics.median(ts):7.2f} ms  p95 {ts[int(0.95 * len(ts))]:7.2f} ms  "
        f"mean {statistics.mean(ts):7.2f} ms  disk reads/query {statistics.mean(i[0] for i in ios):5.1f}  "
        f"KB/query {statistics.mean(i[1] for i in ios) / 1024:7.1f}"
    )


def terms(q):
    return "".join(c if c.isalnum() else " " for c in q.lower()).split()


def run_tantivy(n):
    open_ts, search_ts, open_io, search_io = [], [], [], []
    for q in queries:
        if not terms(q):
            continue
        gc.collect()
        drop()
        a = vda()
        t = time.perf_counter()
        index = tantivy.Index.open(TANTIVY)
        searcher = index.searcher()
        t1 = time.perf_counter()
        b = vda()
        hits = searcher.search(index.parse_query(" ".join(terms(q)), ["title", "urltext", "extract"]), n).hits
        [searcher.doc(addr) for _, addr in hits]
        t2 = time.perf_counter()
        c = vda()
        open_ts.append((t1 - t) * 1000)
        search_ts.append((t2 - t1) * 1000)
        open_io.append((b[0] - a[0], b[1] - a[1]))
        search_io.append((c[0] - b[0], c[1] - b[1]))
        del searcher, index
    summary("tantivy open", open_ts, open_io)
    summary(f"tantivy top{n} search + fetch", search_ts, search_io)


def run_mwmbl():
    ts, ios = [], []
    with TinyIndex(Document, MWMBL) as idx:
        ranker = HeuristicRanker(idx, None)
        for q in queries:
            drop()
            a = vda()
            t = time.perf_counter()
            ranker.retrieve(q + " ")
            ts.append((time.perf_counter() - t) * 1000)
            b = vda()
            ios.append((b[0] - a[0], b[1] - a[1]))
    summary("mwmbl 32k retrieve", ts, ios)


# Raw device calibration: one random 4 KB read in each of the 128 MB index files, cold.
fd = os.open(MWMBL, os.O_RDONLY)
size = os.fstat(fd).st_size
ts = []
for _ in range(200):
    drop()
    off = random.randrange(size // 4096) * 4096
    t = time.perf_counter()
    os.pread(fd, 4096, off)
    ts.append((time.perf_counter() - t) * 1000)
print(f"raw cold 4 KB pread: p50 {statistics.median(ts):.3f} ms")
run_mwmbl()
run_tantivy(10)
run_tantivy(100)
