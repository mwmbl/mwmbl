# Index efficiency benchmark

Compares the TinyIndex (hashed 4 KB pages, each document copied onto the page of every term it is
indexed under) with a tantivy inverted index on the same corpus: documents per MB, NDCG@10 and
query latency. It also tries indexing each document under fewer, better-chosen terms, with and
without doc2query.

Report with charts: https://claude.ai/artifact/3x3QkNgwX7YzRWBu1WJ6jr

## Setup

- **Corpus:** 64,053 documents. That is every judged pool candidate in `devdata/llm_relabel`
  (41,824), plus the documents of `devdata/index-v2.tinysearch` (22,467) as distractors.
- **Queries:** the 849 pass-3 queries, scored by NDCG@10 with gain = pass-3 relevance (0–3).
  Unjudged documents count as 0.
- **Mwmbl:** the real indexing path (`preprocess_documents` → `index_pages`) into 4 KB pages,
  searched with `HeuristicRanker`. The production LTR ranker is not used.
- **Tantivy:** title, URL (tokenized as we tokenize URLs) and extract, indexed and stored, with
  BM25 ranking.

## Running

Run from the repo root. Redis must be running (`redis-server --daemonize yes`), because
`django.setup()` loads the blacklist. The logged `ImproperlyConfigured` tracebacks are from the
blacklist snapshot failing without a database; they don't affect the results. Tantivy is not a
project dependency, so add it with `--with`.

| Script | What it measures | Run time on 4 CPUs |
|---|---|---|
| `index_efficiency.py OUT 4096,8192,...` | Size, docs kept and NDCG for tantivy and for mwmbl at each page count | ~4 min per page count |
| `speed_warm.py OUT` | Warm-cache latency. Builds the 32k-page index and the tantivy index used by `speed_cold.py` | ~5 min |
| `speed_cold.py OUT` | Cold-cache latency and disk reads per query. Needs root to drop the page cache | ~5 min |
| `page_bytes.py OUT/mwmbl-speed.tinysearch` | Page fill, copies per doc, field shares, and what a trained zstd dictionary or dropping extracts would save | ~1 min |
| `term_selection.py OUT VARIANTS PAGES` | NDCG at each size when docs are indexed under different term sets; appends to `OUT/variants.jsonl` | ~4 min per build |
| `dump_corpus.py OUT` and `doc2query_generate.py` | doc2query generation for the `d2q*` term variants (separate venv, see its docstring) | ~2.3 h for the full corpus |

```bash
uv run --with tantivy python scripts/index_benchmark/index_efficiency.py /tmp/ib 4096,8192,16384,32768
```

`term_selection.py` swaps out `tokenize_document` for `preprocess_documents`, so a new term-selection
strategy is a new entry in its `SELECTORS`. To benchmark a different index structure, reuse
`index_efficiency.load()` and `ndcg()` so the corpus and scoring stay comparable.

## Results (November 2026)

| System | MB | Docs kept | Docs/MB | NDCG@10 |
|---|---|---|---|---|
| tantivy BM25 | 14.8 | 64,053 | 4,343 | 0.591 |
| tantivy, top 100 re-ranked by our `score_result` | 14.8 | 64,053 | 4,343 | 0.499 |
| mwmbl, 4,096 pages | 16 | 28,647 | 1,790 | 0.062 |
| mwmbl, 16,384 pages | 64 | 56,672 | 885 | 0.188 |
| mwmbl, 32,768 pages | 128 | 58,412 | 456 | 0.408 |
| mwmbl, 131,072 pages | 512 | 58,856 | 115 | 0.446 |

Each document is filed under about 29 terms, and each copy costs about 116 compressed bytes. Pages
are 72% full on average. Full coverage therefore costs about 4.8 KB per document, against about
240 B in tantivy. Production holds 790M documents in 419 GB: about 530 B per document, because
crowding leaves each document on about 4.6 of its pages. Tantivy would need about 160–190 GB for
the same documents.

Term selection, NDCG@10:

| Terms each doc is indexed under | Terms/doc | 32 MB | 64 MB | 128 MB |
|---|---|---|---|---|
| Current: first 10 tokens + bigrams per field | 28.9 | 0.098 | 0.188 | 0.408 |
| Top 10 by IDF × field weight | 9.8 | 0.160 | 0.389 | 0.424 |
| doc2query selection: top 10 of the doc's own terms, generated-query terms first | 9.8 | – | 0.405 | 0.435 |
| doc2query expansion: title + URL + generated-query terms | 23.9 | 0.107 | 0.267 | 0.424 |

doc2query covered 81% of the corpus; generation stopped at a 2-hour limit.

Latency, per query, mwmbl at 32k pages:

| | Warm p50 | Cold p50 | Disk reads/query (cold) |
|---|---|---|---|
| mwmbl `retrieve` | 0.28 ms | 0.79 ms | 3.5 |
| tantivy top 10 + fetch stored docs | 0.08 ms | 3.5 ms | 24 |
| tantivy top 100 + fetch stored docs | 0.51 ms | 6.3 ms | 42 |

## Alternatives at scale

`alternatives.py` compares tantivy with engines that are built for an index the size of production
(790M docs, ~400 GB): Elasticsearch (Lucene), Vespa, Manticore, Xapian and PISA. Meilisearch and Postgres
full-text search are reference points. Typesense, bm25s and SQLite FTS5 were left out: Typesense holds
its whole index in RAM (2–3× the searchable data), bm25s is in-memory too, and SQLite runs on a single node.

The corpus is the 64k benchmark docs followed by MS MARCO documents (3.2M real web pages with URL and title,
the body cut to 160 characters like our extracts). A run indexes the first N docs, so NDCG@10 is always the
849 judged queries, with more distractors as N grows. Cold latency pages out the engine's own mmaps with
`process_madvise(MADV_PAGEOUT)` and then drops the page cache: `drop_caches` alone leaves mapped pages
resident, so every mmap-based engine would look warm.

### Setup

```bash
# MS MARCO documents, cut to our extract length (8.4 GB download, streamed)
curl -s https://msmarco.z22.web.core.windows.net/msmarcoranking/msmarco-docs.tsv.gz | gunzip \
  | python3 -c 'import json,sys
for l in sys.stdin:
    p = l.rstrip("\n").split("\t")
    if len(p) != 4: continue
    b = " ".join(p[3].split()); e = b[:160].rsplit(" ", 1)[0] if len(b) > 160 else b
    print(json.dumps({"title": "" if p[2] == "." else p[2], "url": p[1], "extract": e}))' > msmarco.jsonl
uv run --with tantivy python scripts/index_benchmark/dump_scale_corpus.py CORPUS msmarco.jsonl

# Xapian's bindings come from apt, so the harness runs in a venv on the system Python
apt-get install -y python3-xapian
uv venv --python /usr/bin/python3.12 --system-site-packages VENV
VIRTUAL_ENV=VENV uv pip install tantivy pyterrier-pisa meilisearch 'elasticsearch>=9,<10' psutil psycopg2-binary requests zstandard pymysql
```

Servers: Meilisearch (`MEILISEARCH_BIN`, the release binary), Elasticsearch (`ELASTICSEARCH_HOME`, the
release tarball, owned by and run as the non-root `ES_USER`), Manticore and Vespa (Docker images
`manticoresearch/manticore` and `vespaengine/vespa`; Vespa's app is in `vespa_app/`), Postgres (`PG_DSN`).
Run one engine per process, as root (for the cold-cache measurement):

```bash
VENV/bin/python scripts/index_benchmark/alternatives.py CORPUS OUT 1000000 elasticsearch
```

### Results (November 2026, 4 CPUs, 15 GB RAM)

Report with charts: https://claude.ai/artifact/Bq7jZjh9Ss9GmZao8Z8Ewx

At 3.27M docs. Projected size is bytes per doc × 790M. Latency is top 10 with stored fields, warm and
cold, p50 / p95 in ms. Server latencies include the client round trip (1–3 ms for the HTTP engines).

| Engine | B/doc | 790M projection | NDCG@10 | Warm | Cold | Disk reads/query (cold) | Build | Server RAM |
|---|---|---|---|---|---|---|---|---|
| tantivy | 321 | 254 GB | 0.432 | 0.70 / 16 | 35 / 71 | 299 | 28 s | in-process |
| Elasticsearch 9.4 | 229 | 181 GB | 0.425 | 7.3 / 11 | 21 / 27 | 129 | 246 s | 2.7 GB |
| Manticore 32 | 439 | 347 GB | 0.430 | 1.4 / 55 | 6.6 / 62 | 55 | 240 s | 0.4 GB |
| PISA (+ zstd doc store) | 639 | 505 GB | 0.487 | 1.3 / 2.0 | 13 / 27 | 88 | 82 s | in-process |
| Xapian 1.4 | 898 | 709 GB | 0.487 | 0.63 / 10 | 4.8 / 16 | 73 | 726 s | in-process |
| Vespa | 752 | 594 GB | 0.428 | 7.4 / 166 | 10.5 / 158 | 16 | 1,038 s | 3.6 GB |
| Meilisearch 1.40 | 3,344 | 2.6 TB | 0.515 | 6.1 / 15 | 9.7 / 22 | 16 | 421 s | 4.3 GB |
| Postgres 16 GIN + `ts_rank` | 962 | 760 GB | 0.390 | 30 / 846 | 309 / 2,410 | 19,665 | 233 s | shared |

How each engine scales, from 256k to 1M to 3.27M docs:

| Engine | B/doc | Warm p95 | Cold p50 | Cold reads/query |
|---|---|---|---|---|
| tantivy | 330 → 325 → 321 | 1.4 → 5.2 → 16 | 12 → 16 → 35 | 93 → 135 → 299 |
| Elasticsearch | 257 → 230 → 229 | 6.3 → 7.7 → 11 | 9.6 → 14 → 21 | 31 → 59 → 129 |
| Manticore | 423 → 438 → 439 | 5.4 → 20 → 55 | 3.5 → 4.7 → 6.6 | 21 → 34 → 55 |
| PISA | 650 → 650 → 639 | 1.6 → 1.8 → 2.0 | 6.8 → 9.8 → 13 | 42 → 61 → 88 |
| Xapian | 871 → 896 → 898 | 1.1 → 3.4 → 10 | 1.3 → 2.2 → 4.8 | 17 → 32 → 73 |
| Vespa | 729 → 774 → 752 | 20 → 58 → 166 | 11 → 12 → 10.5 | 25 → 28 → 16 |
| Meilisearch | 3,291 → 4,940 → 3,344 | 6.0 → 10 → 15 | 16 → 7.9 → 9.7 | 99 → 15 → 16 |
| Postgres | 967 → 977 → 962 | 102 → 301 → 846 | 11 → 89 → 309 | 1,513 → 6,207 → 19,665 |

- **Size:** Elasticsearch (with `best_compression`) and tantivy are the only two that would fit production
  in less than the current 419 GB. Meilisearch would need about 2.6 TB and holds much of its index in RAM.
- **Cold latency**, which is what a 400 GB index on a server with less RAM mostly sees: Xapian is best at
  every size. Tantivy's disk reads per query grow fastest (93 → 299), so it is the slowest cold at 3.27M
  apart from Postgres. Vespa and Meilisearch do few cold reads because they keep a large part of the index
  in process memory (3.6 and 4.3 GB here), which cannot be evicted and would not fit at 790M docs.
- **Tail latency:** Postgres (`ts_rank` scores every matching row) and Vespa's and Manticore's p95 grow
  fastest with corpus size. PISA's p95 stays flat, but its index is static and must be rebuilt to update.
- **NDCG:** PISA and Xapian (all fields in one BM25 field) hold up better with more distractors than the
  engines that sum per-field BM25 (tantivy, Elasticsearch, Vespa): 0.487 against about 0.43. That is a
  schema choice that tantivy could make too, not an engine difference. Meilisearch's own ranking, which
  favours title and proximity matches, scores best at 3.27M (0.515).
- **Caveats:** one machine, one shard, sequential queries; the largest corpus is 0.4% of production, so the
  790M figures are linear extrapolations. Postgres's 128 MB `shared_buffers` survive the cold step.
  Meilisearch's size at 1M is an outlier that we did not investigate.
