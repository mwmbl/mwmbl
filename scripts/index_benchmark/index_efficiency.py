"""Docs/MB vs NDCG@10: mwmbl TinyIndex (hashed 4 KB pages) vs a tantivy inverted index.

usage (from the repo root): uv run --with tantivy python scripts/index_benchmark/index_efficiency.py OUT PAGES[,PAGES...]

Corpus: every judged pool candidate in devdata/llm_relabel + the dev index's docs as distractors.
Queries: the 849 pass-3 queries; gain = pass-3 relevance (0-3), unjudged = 0.
"""

import json
import math
import os
import shutil
import sys
from urllib.parse import unquote

import django
import zstandard

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "mwmbl.settings_dev")
django.setup()
from django.conf import settings  # noqa: E402

settings.BLACKLIST_FILTER_AT_RETRIEVAL = False

import tantivy  # noqa: E402

from mwmbl.indexer.index import prepare_url_for_tokenizing  # noqa: E402
from mwmbl.indexer.index_batches import index_pages, preprocess_documents  # noqa: E402
from mwmbl.tinysearchengine.indexer import Document, TinyIndex  # noqa: E402
from mwmbl.tinysearchengine.rank import HeuristicRanker, score_result  # noqa: E402

RELABEL = "devdata/llm_relabel"
K = 10


def load():
    docs = {}
    for line in open(f"{RELABEL}/pass2_pool.jsonl"):
        for c in json.loads(line)["candidates"]:
            docs[c["url"]] = Document(c["title"], c["url"], c["extract"])
    with TinyIndex(Document, "devdata/index-v2.tinysearch") as idx:
        for i in range(idx.num_pages):
            for d in idx.get_page(i):
                docs.setdefault(d.url, Document(d.title, d.url, d.extract))
    judgments = {}
    for line in open(f"{RELABEL}/pass3_judgments.jsonl"):
        r = json.loads(line)
        judgments.setdefault(r["query"], {})[r["url"]] = r["relevance"]
    return list(docs.values()), judgments


def ndcg(urls, rels):
    gains = [rels.get(u, 0) for u in urls[:K]]
    dcg = sum(g / math.log2(i + 2) for i, g in enumerate(gains))
    ideal = sorted(rels.values(), reverse=True)[:K]
    idcg = sum(g / math.log2(i + 2) for i, g in enumerate(ideal))
    return dcg / idcg if idcg else 0.0


def dedupe(urls):
    seen, out = set(), []
    for u in urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def mean(xs):
    return sum(xs) / len(xs)


def mwmbl_run(out, docs, judgments, num_pages):
    path = f"{out}/mwmbl-{num_pages}.tinysearch"
    if os.path.exists(path):
        os.remove(path)
    TinyIndex.create(Document, path, num_pages=num_pages, page_size=4096)
    index_pages(path, preprocess_documents(docs, path))
    size = os.path.getsize(path)
    with TinyIndex(Document, path) as idx:
        stored = {d.url for i in range(num_pages) for d in idx.get_page(i)}
        ranker = HeuristicRanker(idx, None)
        scores = [ndcg(dedupe(d.url for d in ranker.search(q + " ", [], False)), rels) for q, rels in judgments.items()]
    os.remove(path)
    return dict(system=f"mwmbl {num_pages} pages", bytes=size, docs=len(stored), ndcg=mean(scores))


def tantivy_build(docs, path, positions):
    shutil.rmtree(path, ignore_errors=True)
    os.makedirs(path)
    sb = tantivy.SchemaBuilder()
    index_option = "position" if positions else "freq"
    for field in ("title", "urltext", "extract"):
        sb.add_text_field(field, stored=field != "urltext", index_option=index_option)
    sb.add_text_field("url", stored=True, tokenizer_name="raw", index_option="basic")
    index = tantivy.Index(sb.build(), path=path)
    writer = index.writer(heap_size=500_000_000, num_threads=1)
    for d in docs:
        writer.add_document(
            tantivy.Document(
                title=d.title, url=d.url, urltext=prepare_url_for_tokenizing(unquote(d.url)), extract=d.extract
            )
        )
    writer.commit()
    writer.wait_merging_threads()
    index.reload()
    size = sum(os.path.getsize(os.path.join(path, f)) for f in os.listdir(path))
    return index, size


def tantivy_run(out, docs, judgments, positions):
    index, size = tantivy_build(docs, f"{out}/tantivy-{positions}", positions)
    searcher = index.searcher()
    bm25, rerank = [], []
    for q, rels in judgments.items():
        terms = [t for t in "".join(c if c.isalnum() else " " for c in q.lower()).split()]
        if not terms:
            bm25.append(0.0)
            rerank.append(0.0)
            continue
        query = index.parse_query(" ".join(terms), ["title", "urltext", "extract"])
        hits = [searcher.doc(addr) for _, addr in searcher.search(query, 100).hits]
        hit_docs = [Document(h["title"][0], h["url"][0], h["extract"][0]) for h in hits]
        bm25.append(ndcg([d.url for d in hit_docs], rels))
        tokens = q.lower().split()
        reranked = sorted(hit_docs, key=lambda d: score_result(tokens, d, True), reverse=True)
        rerank.append(ndcg([d.url for d in reranked], rels))
    label = "tantivy" + (" +positions" if positions else "")
    return [
        dict(system=f"{label} BM25", bytes=size, docs=len(docs), ndcg=mean(bm25)),
        dict(system=f"{label} BM25 top100 -> mwmbl score_result", bytes=size, docs=len(docs), ndcg=mean(rerank)),
    ]


def main():
    out = sys.argv[1]
    os.makedirs(out, exist_ok=True)
    docs, judgments = load()
    raw = json.dumps([[d.title, d.url, d.extract] for d in docs]).encode()
    rows = [
        dict(
            system="floor: zstd-19 of stored fields only",
            bytes=len(zstandard.compress(raw, 19)),
            docs=len(docs),
            ndcg=float("nan"),
        )
    ]
    rows += tantivy_run(out, docs, judgments, positions=False)
    rows += tantivy_run(out, docs, judgments, positions=True)
    for num_pages in [int(p) for p in sys.argv[2].split(",")]:
        rows.append(mwmbl_run(out, docs, judgments, num_pages))
        print(rows[-1], flush=True)
    print(f"\ncorpus {len(docs)} docs, {len(judgments)} queries\n")
    print(f"{'system':48} {'MB':>7} {'docs':>7} {'docs/MB':>8} {'NDCG@10':>8}")
    for r in rows:
        mb = r["bytes"] / 2**20
        print(f"{r['system']:48} {mb:7.2f} {r['docs']:7d} {r['docs'] / mb:8.0f} {r['ndcg']:8.3f}")
    json.dump(rows, open(f"{out}/results.json", "w"), indent=1)


if __name__ == "__main__":
    main()
