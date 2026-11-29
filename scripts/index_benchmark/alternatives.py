"""Size, NDCG@10 and warm latency for alternatives to tantivy, on the corpus and queries of index_efficiency.py.

usage (from the repo root):
  uv run --with tantivy --with bm25s --with pyterrier-pisa --with meilisearch --with typesense \
      --with 'elasticsearch>=9,<10' --with psutil python scripts/index_benchmark/alternatives.py OUT ENGINE[,ENGINE...]

Appends one JSON line per engine to OUT/alternatives.jsonl. Engines are the keys of ENGINES.

Every engine indexes title, URL (tokenized as we tokenize URLs) and extract, stores title, URL and extract,
and answers each query with the OR of its lowercased alphanumeric tokens, as tantivy does in
index_efficiency.py. Latency is per query for the top 10 with their stored fields, measured on a second
pass over all queries, so the cache is warm. Server engines are timed through their HTTP client, as Mwmbl
would call them.

Servers are started by this script from binaries named by environment variables:
  MEILISEARCH_BIN, TYPESENSE_BIN, ELASTICSEARCH_HOME (Elasticsearch refuses to run as root: set ES_USER).
Postgres is reached through PG_DSN (default "dbname=ib").
"""

import json
import os
import shutil
import sqlite3
import statistics
import subprocess
import sys
import time
from urllib.parse import unquote

import index_efficiency as ie
import psutil
import requests
import zstandard

from mwmbl.indexer.index import prepare_url_for_tokenizing

K = 10
BLOCK = 16384


def terms(q):
    return "".join(c if c.isalnum() else " " for c in q.lower()).split()


def du(path):
    """Allocated bytes under path, so sparse or preallocated files count only what they use."""
    out = subprocess.run(["du", "-sB1", path], capture_output=True, text=True, check=True).stdout
    return int(out.split()[0])


def block_store_bytes(docs):
    """A tantivy-like doc store, zstd-3 over 16 KB blocks, for engines that keep only postings."""
    compressor = zstandard.ZstdCompressor(level=3)
    total, block = 0, bytearray()
    for d in docs:
        block += json.dumps([d.title, d.url, d.extract]).encode() + b"\n"
        if len(block) >= BLOCK:
            total += len(compressor.compress(bytes(block)))
            block = bytearray()
    return total + len(compressor.compress(bytes(block)))


def rows(docs):
    for i, d in enumerate(docs):
        yield dict(
            id=i, title=d.title, url=d.url, urltext=prepare_url_for_tokenizing(unquote(d.url)), extract=d.extract
        )


def tree_rss(pid):
    proc = psutil.Process(pid)
    return sum(p.memory_info().rss for p in [proc, *proc.children(recursive=True)])


def wait_for(url, timeout=180):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if requests.get(url, timeout=2).status_code < 500:
                return
        except requests.ConnectionError:
            pass
        time.sleep(1)
    raise TimeoutError(url)


def evaluate(search, judgments):
    """search(terms) -> top-10 URLs. First pass scores NDCG and warms caches; second pass is timed."""
    queries = [(terms(q), rels) for q, rels in judgments.items()]
    scores = [ie.ndcg(search(t), rels) if t else 0.0 for t, rels in queries]
    times = []
    for t, _ in queries:
        if not t:
            continue
        start = time.perf_counter()
        search(t)
        times.append((time.perf_counter() - start) * 1000)
    times.sort()
    return dict(
        ndcg=ie.mean(scores),
        p50_ms=statistics.median(times),
        p95_ms=times[int(0.95 * len(times))],
        mean_ms=statistics.mean(times),
    )


def run_tantivy(out, docs, judgments):
    start = time.time()
    index, size = ie.tantivy_build(docs, f"{out}/tantivy", positions=False)
    build_s = time.time() - start
    searcher = index.searcher()

    def search(t):
        query = index.parse_query(" ".join(t), ["title", "urltext", "extract"])
        return [searcher.doc(a)["url"][0] for _, a in searcher.search(query, K).hits]

    return dict(system="tantivy BM25", bytes=size, build_s=build_s, **evaluate(search, judgments))


def run_sqlite(out, docs, judgments):
    path = f"{out}/fts5.sqlite"
    if os.path.exists(path):
        os.remove(path)
    start = time.time()
    db = sqlite3.connect(path)
    db.execute("create table store(id integer primary key, title text, url text, extract text)")
    # Contentless: the stored fields live once, in store; FTS5 keeps only postings and column sizes for bm25.
    db.execute("create virtual table fts using fts5(title, urltext, extract, content='', tokenize='unicode61')")
    for r in rows(docs):
        db.execute("insert into store values (?, ?, ?, ?)", (r["id"], r["title"], r["url"], r["extract"]))
        db.execute(
            "insert into fts(rowid, title, urltext, extract) values (?, ?, ?, ?)",
            (r["id"], r["title"], r["urltext"], r["extract"]),
        )
    db.execute("insert into fts(fts) values ('optimize')")
    db.commit()
    db.execute("vacuum")
    build_s = time.time() - start
    sql = (
        "select s.title, s.url, s.extract from fts join store s on s.id = fts.rowid "
        "where fts match ? order by rank limit ?"
    )

    def search(t):
        match = " OR ".join(f'"{w}"' for w in t)
        return [url for _, url, _ in db.execute(sql, (match, K))]

    return dict(system="SQLite FTS5 bm25", bytes=os.path.getsize(path), build_s=build_s, **evaluate(search, judgments))


def run_postgres(out, docs, judgments):
    import psycopg2

    conn = psycopg2.connect(os.environ.get("PG_DSN", "dbname=ib"))
    conn.autocommit = True
    cur = conn.cursor()
    start = time.time()
    cur.execute("drop table if exists fts_docs")
    cur.execute("create table fts_docs(id int primary key, title text, url text, extract text, tsv tsvector)")
    batch = []
    insert = (
        "insert into fts_docs select id, title, url, extract, "
        "setweight(to_tsvector('simple', title), 'A') || setweight(to_tsvector('simple', urltext), 'B') "
        "|| to_tsvector('simple', extract) from json_populate_recordset(null::fts_input, %s)"
    )
    cur.execute("drop type if exists fts_input")
    cur.execute("create type fts_input as (id int, title text, url text, urltext text, extract text)")
    for r in rows(docs):
        batch.append(r)
        if len(batch) == 5000:
            cur.execute(insert, (json.dumps(batch),))
            batch = []
    cur.execute(insert, (json.dumps(batch),))
    cur.execute("create index fts_docs_tsv on fts_docs using gin(tsv)")
    cur.execute("vacuum analyze fts_docs")
    build_s = time.time() - start
    cur.execute("select pg_total_relation_size('fts_docs')")
    size = cur.fetchone()[0]
    sql = (
        "select title, url, extract from fts_docs, to_tsquery('simple', %s) q "
        "where tsv @@ q order by ts_rank(tsv, q) desc limit %s"
    )

    def search(t):
        cur.execute(sql, (" | ".join(t), K))
        return [url for _, url, _ in cur.fetchall()]

    return dict(system="Postgres GIN + ts_rank", bytes=size, build_s=build_s, **evaluate(search, judgments))


def run_pisa(out, docs, judgments):
    import pyterrier_pisa

    path = f"{out}/pisa"
    shutil.rmtree(path, ignore_errors=True)
    start = time.time()
    index = pyterrier_pisa.PisaIndex(path, stemmer="none", stops="none", threads=4)
    index.index({"docno": str(r["id"]), "text": f"{r['title']} {r['urltext']} {r['extract']}"} for r in rows(docs))
    build_s = time.time() - start
    retriever = index.bm25(num_results=K)

    def search(t):
        hits = retriever.search(" ".join(t))
        return [docs[int(n)].url for n in hits["docno"]]

    postings = du(path)
    return dict(
        system="PISA BM25 (+ zstd block store)",
        bytes=postings + block_store_bytes(docs),
        postings_bytes=postings,
        build_s=build_s,
        **evaluate(search, judgments),
    )


def run_bm25s(out, docs, judgments):
    import bm25s

    path = f"{out}/bm25s"
    shutil.rmtree(path, ignore_errors=True)
    start = time.time()
    corpus = [terms(f"{r['title']} {r['urltext']} {r['extract']}") for r in rows(docs)]
    retriever = bm25s.BM25()
    retriever.index(corpus, show_progress=False)
    retriever.save(path)
    build_s = time.time() - start
    vocab = retriever.vocab_dict

    def search(t):
        known = [w for w in t if w in vocab]
        if not known:
            return []
        ids, _ = retriever.retrieve([known], k=K, show_progress=False)
        return [docs[i].url for i in ids[0]]

    postings = du(path)
    return dict(
        system="bm25s (+ zstd block store)",
        bytes=postings + block_store_bytes(docs),
        postings_bytes=postings,
        build_s=build_s,
        **evaluate(search, judgments),
    )


def run_meilisearch(out, docs, judgments, matching_strategy):
    import meilisearch

    data = f"{out}/meili-{matching_strategy}"
    shutil.rmtree(data, ignore_errors=True)
    server = subprocess.Popen(
        [os.environ["MEILISEARCH_BIN"], "--db-path", data, "--http-addr", "127.0.0.1:7700", "--no-analytics",
         "--env", "development"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    try:
        wait_for("http://127.0.0.1:7700/health")
        client = meilisearch.Client("http://127.0.0.1:7700")
        start = time.time()
        client.wait_for_task(client.create_index("docs", {"primaryKey": "id"}).task_uid)
        index = client.index("docs")
        settings_task = index.update_settings(
            {
                "searchableAttributes": ["title", "urltext", "extract"],
                "displayedAttributes": ["title", "url", "extract"],
            }
        )
        client.wait_for_task(settings_task.task_uid)
        all_rows = list(rows(docs))
        tasks = [index.add_documents(all_rows[i : i + 10000]).task_uid for i in range(0, len(all_rows), 10000)]
        for uid in tasks:
            client.wait_for_task(uid, timeout_in_ms=3_600_000, interval_in_ms=500)
        build_s = time.time() - start

        def search(t):
            hits = index.search(" ".join(t), {"limit": K, "matchingStrategy": matching_strategy})["hits"]
            return [h["url"] for h in hits]

        result = evaluate(search, judgments)
        return dict(
            system=f"Meilisearch, matchingStrategy={matching_strategy}",
            bytes=du(data),
            ram_bytes=tree_rss(server.pid),
            build_s=build_s,
            **result,
        )
    finally:
        server.terminate()
        server.wait()


def run_typesense(out, docs, judgments):
    import typesense

    data = f"{out}/typesense"
    shutil.rmtree(data, ignore_errors=True)
    os.makedirs(data)
    server = subprocess.Popen(
        [os.environ["TYPESENSE_BIN"], "--data-dir", data, "--api-key", "bench", "--api-port", "8108",
         "--api-address", "127.0.0.1"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    try:
        wait_for("http://127.0.0.1:8108/health")
        client = typesense.Client(
            {"nodes": [{"host": "127.0.0.1", "port": "8108", "protocol": "http"}], "api_key": "bench",
             "connection_timeout_seconds": 600}
        )  # fmt: skip
        start = time.time()
        client.collections.create(
            {
                "name": "docs",
                "fields": [
                    {"name": "title", "type": "string"},
                    {"name": "url", "type": "string", "index": False, "optional": True},
                    {"name": "urltext", "type": "string"},
                    {"name": "extract", "type": "string"},
                ],
            }
        )
        all_rows = [{**r, "id": str(r["id"])} for r in rows(docs)]
        for i in range(0, len(all_rows), 10000):
            client.collections["docs"].documents.import_(all_rows[i : i + 10000], {"action": "create"})
        build_s = time.time() - start
        params = {
            "query_by": "title,urltext,extract",
            "per_page": K,
            "prefix": "false",
            "include_fields": "title,url,extract",
        }

        def search(t):
            hits = client.collections["docs"].documents.search({**params, "q": " ".join(t)})["hits"]
            return [h["document"]["url"] for h in hits]

        result = evaluate(search, judgments)
        return dict(system="Typesense", bytes=du(data), ram_bytes=tree_rss(server.pid), build_s=build_s, **result)
    finally:
        server.terminate()
        server.wait()


def run_elasticsearch(out, docs, judgments, codec):
    from elasticsearch import Elasticsearch, helpers

    data = f"{out}/es-{codec}"
    shutil.rmtree(data, ignore_errors=True)
    os.makedirs(data)
    user = os.environ["ES_USER"]
    shutil.chown(data, user)
    home = os.environ["ELASTICSEARCH_HOME"]
    env = {**os.environ, "ES_JAVA_OPTS": "-Xms1g -Xmx1g"}
    server = subprocess.Popen(
        ["runuser", "-u", user, "--", f"{home}/bin/elasticsearch", "-E", "discovery.type=single-node",
         "-E", "xpack.security.enabled=false", "-E", f"path.data={data}", "-E", f"path.logs={data}",
         "-E", "http.port=9200", "-E", "xpack.ml.enabled=false"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
    )  # fmt: skip
    try:
        wait_for("http://127.0.0.1:9200/_cluster/health")
        es = Elasticsearch("http://127.0.0.1:9200", request_timeout=600)
        start = time.time()
        es.indices.create(
            index="docs",
            settings={"number_of_shards": 1, "number_of_replicas": 0, "refresh_interval": "-1", "codec": codec},
            mappings={
                "_source": {"excludes": ["urltext"]},
                "properties": {
                    "title": {"type": "text"},
                    "url": {"type": "keyword", "index": False, "doc_values": False},
                    "urltext": {"type": "text"},
                    "extract": {"type": "text"},
                },
            },
        )
        actions = ({"_index": "docs", "_id": r["id"], "_source": r} for r in rows(docs))
        helpers.bulk(es, actions, chunk_size=5000)
        es.indices.refresh(index="docs")
        es.indices.forcemerge(index="docs", max_num_segments=1)
        es.indices.refresh(index="docs")
        build_s = time.time() - start
        size = es.indices.stats(index="docs")["indices"]["docs"]["primaries"]["store"]["size_in_bytes"]

        def search(t):
            hits = es.search(
                index="docs",
                size=K,
                request_cache=False,
                source=["title", "url", "extract"],
                query={
                    "multi_match": {
                        "query": " ".join(t),
                        "fields": ["title", "urltext", "extract"],
                        "type": "most_fields",
                    }
                },
            )["hits"]["hits"]
            return [h["_source"]["url"] for h in hits]

        result = evaluate(search, judgments)
        return dict(
            system=f"Elasticsearch (Lucene) BM25, codec={codec}",
            bytes=size,
            ram_bytes=tree_rss(server.pid),
            build_s=build_s,
            **result,
        )
    finally:
        server.terminate()
        server.wait()


ENGINES = {
    "tantivy": run_tantivy,
    "sqlite": run_sqlite,
    "postgres": run_postgres,
    "pisa": run_pisa,
    "bm25s": run_bm25s,
    "meilisearch": lambda o, d, j: run_meilisearch(o, d, j, "last"),
    "meilisearch-frequency": lambda o, d, j: run_meilisearch(o, d, j, "frequency"),
    "typesense": run_typesense,
    "elasticsearch": lambda o, d, j: run_elasticsearch(o, d, j, "default"),
    "elasticsearch-best": lambda o, d, j: run_elasticsearch(o, d, j, "best_compression"),
}


def main():
    out = sys.argv[1]
    os.makedirs(out, exist_ok=True)
    docs, judgments = ie.load()
    for name in sys.argv[2].split(","):
        row = ENGINES[name](out, docs, judgments)
        row["docs_per_mb"] = len(docs) / (row["bytes"] / 2**20)
        print(json.dumps(row), flush=True)
        with open(f"{out}/alternatives.jsonl", "a") as f:
            f.write(json.dumps(row) + "\n")


if __name__ == "__main__":
    main()
