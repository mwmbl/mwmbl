"""Warm-cache query latency: tantivy vs mwmbl retrieve (+ heuristic ranking) on a 32k-page index.

usage: uv run --with tantivy python scripts/index_benchmark/speed_warm.py OUT
Builds OUT/mwmbl-speed.tinysearch (reused by speed_cold.py) and OUT/tantivy-speed.
"""

import os
import statistics
import sys
import time

import index_efficiency as ie

from mwmbl.indexer.index_batches import index_pages, preprocess_documents
from mwmbl.tinysearchengine.indexer import Document, TinyIndex
from mwmbl.tinysearchengine.rank import HeuristicRanker

OUT = sys.argv[1]
docs, judgments = ie.load()
queries = list(judgments)


def timed(fn):
    for q in queries:
        fn(q)  # warm page cache
    ts = []
    for q in queries:
        t = time.perf_counter()
        fn(q)
        ts.append((time.perf_counter() - t) * 1000)
    ts.sort()
    return f"p50 {statistics.median(ts):6.2f} ms  p95 {ts[int(0.95 * len(ts))]:6.2f} ms  mean {statistics.mean(ts):6.2f} ms"


index, _ = ie.tantivy_build(docs, f"{OUT}/tantivy-speed", False)
searcher = index.searcher()


def tq(q, n):
    terms = "".join(c if c.isalnum() else " " for c in q.lower()).split()
    if not terms:
        return
    hits = searcher.search(index.parse_query(" ".join(terms), ["title", "urltext", "extract"]), n).hits
    [searcher.doc(a) for _, a in hits]


print("tantivy top10 + fetch     ", timed(lambda q: tq(q, 10)))
print("tantivy top100 + fetch    ", timed(lambda q: tq(q, 100)))

path = f"{OUT}/mwmbl-speed.tinysearch"
if not os.path.exists(path):
    TinyIndex.create(Document, path, num_pages=32768, page_size=4096)
    index_pages(path, preprocess_documents(docs, path))
with TinyIndex(Document, path) as idx:
    ranker = HeuristicRanker(idx, None)
    print("mwmbl 32k retrieve only   ", timed(lambda q: ranker.retrieve(q + " ")))
    print("mwmbl 32k retrieve + rank ", timed(lambda q: ranker.search(q + " ", [], False)))
