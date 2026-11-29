"""Size, NDCG@10 and warm and cold latency for alternatives to tantivy, at several corpus sizes.

usage: python scripts/index_benchmark/alternatives.py CORPUS_DIR OUT N ENGINE[,ENGINE...]

CORPUS_DIR is written by dump_scale_corpus.py. N is how many of its documents to index; the 64k benchmark
documents come first, so NDCG@10 is always over the same 849 judged queries, with MS MARCO documents as extra
distractors. One JSON line per engine is appended to OUT/alternatives.jsonl. See the README for setup.

Every engine indexes title, URL (tokenized as we tokenize URLs) and extract, stores title, URL and extract,
and answers each query with the OR of its lowercased alphanumeric tokens, ranked by the engine's BM25.
Meilisearch is the exception: it has no BM25 and no plain OR, so it runs with its own ranking rules, matching
strategy, typo tolerance and prefix matching. Term positions are left out wherever the engine allows it
(tantivy, Elasticsearch, Xapian, Manticore, PISA); Vespa, Meilisearch and Postgres always keep them.

Warm latency is per query for the top 10 with their stored fields, on a second pass over all queries. Cold
latency evicts the engine's data before each of 200 queries, which needs root. Server engines are timed
through their client, as Mwmbl would call them.
"""

import bisect
import ctypes
import json
import math
import os
import random
import shutil
import statistics
import subprocess
import sys
import time

import meilisearch
import psutil
import psycopg2
import pymysql
import pyterrier_pisa
import requests
import tantivy
import xapian
import zstandard
from elasticsearch import Elasticsearch as ElasticsearchClient
from elasticsearch import helpers as elasticsearch_helpers

K = 10
COLD_QUERIES = 200
HERE = os.path.dirname(os.path.abspath(__file__))


def terms(q):
    return "".join(c if c.isalnum() else " " for c in q.lower()).split()


def ndcg(urls, rels):
    gains = [rels.get(u, 0) for u in urls[:K]]
    dcg = sum(g / math.log2(i + 2) for i, g in enumerate(gains))
    ideal = sorted(rels.values(), reverse=True)[:K]
    idcg = sum(g / math.log2(i + 2) for i, g in enumerate(ideal))
    return dcg / idcg if idcg else 0.0


def du(path):
    """Allocated bytes, so sparse or preallocated files count only what they use."""
    out = subprocess.run(["du", "-sB1", path], capture_output=True, text=True, check=True).stdout
    return int(out.split()[0])


class BlockStore:
    """A tantivy-like doc store, zstd-3 over 16 KB blocks, for PISA, which keeps only postings.
    Reads go through pread rather than mmap, so dropping the page cache makes them cold."""

    def __init__(self, docs, path):
        compressor = zstandard.ZstdCompressor(level=3)
        self.first_docs, self.offsets = [], [0]
        block = bytearray()
        with open(path, "wb") as f:

            def flush():
                f.write(compressor.compress(bytes(block)))
                self.offsets.append(f.tell())

            for i, d in enumerate(docs):
                if not block:
                    self.first_docs.append(i)
                block += json.dumps([d["title"], d["url"], d["extract"]]).encode() + b"\n"
                if len(block) >= 16384:
                    flush()
                    block = bytearray()
            if block:
                flush()
        self.fd = os.open(path, os.O_RDONLY)
        self.decompressor = zstandard.ZstdDecompressor()

    def get(self, doc_id):
        index = bisect.bisect_right(self.first_docs, doc_id) - 1
        start, end = self.offsets[index], self.offsets[index + 1]
        block = self.decompressor.decompress(os.pread(self.fd, end - start, start))
        return json.loads(block.split(b"\n")[doc_id - self.first_docs[index]])


def tree_rss(pid):
    proc = psutil.Process(pid)
    return sum(p.memory_info().rss for p in [proc, *proc.children(recursive=True)])


def docker_pid(name):
    out = subprocess.run(
        ["docker", "inspect", "-f", "{{.State.Pid}}", name], capture_output=True, text=True, check=True
    )
    return int(out.stdout)


def assert_running(server):
    """A server left over from an earlier run would answer wait_for while ours failed to bind its port."""
    assert server.poll() is None, f"server exited with {server.returncode}"


def wait_for(url, timeout=600):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if requests.get(url, timeout=2).status_code == 200:
                return
        except requests.ConnectionError:
            pass
        time.sleep(1)
    raise TimeoutError(url)


LIBC = ctypes.CDLL(None, use_errno=True)
SYS_PIDFD_OPEN, SYS_PROCESS_MADVISE, MADV_PAGEOUT = 434, 440, 21


class IoVec(ctypes.Structure):
    _fields_ = [("base", ctypes.c_void_p), ("len", ctypes.c_size_t)]


def page_out(pid, marker):
    """Evict pid's file mappings whose path contains marker. drop_caches skips pages a process has mapped,
    so without this every mmap-based engine (tantivy, Lucene, LMDB, Vespa) would stay warm."""
    ranges = []
    for line in open(f"/proc/{pid}/maps"):
        parts = line.split(maxsplit=5)
        if len(parts) == 6 and marker in parts[5]:
            lo, hi = (int(x, 16) for x in parts[0].split("-"))
            ranges.append(IoVec(lo, hi - lo))
    pidfd = LIBC.syscall(SYS_PIDFD_OPEN, pid, 0)
    assert pidfd >= 0, os.strerror(ctypes.get_errno())
    for start in range(0, len(ranges), 512):
        chunk = ranges[start : start + 512]
        result = LIBC.syscall(SYS_PROCESS_MADVISE, pidfd, (IoVec * len(chunk))(*chunk), len(chunk), MADV_PAGEOUT, 0)
        assert result >= 0, os.strerror(ctypes.get_errno())
    os.close(pidfd)


def resident_data_bytes(pid, marker):
    """Bytes of pid's data mappings still in memory, to check that page_out worked."""
    total, current = 0, False
    for line in open(f"/proc/{pid}/smaps"):
        fields = line.split()
        if "-" in fields[0] and len(fields) >= 5:
            current = len(fields) == 6 and marker in fields[5]
        elif current and fields[0] == "Rss:":
            total += int(fields[1]) * 1024
    return total


def make_cold(engine):
    """Evict the engine's data, and return how many bytes of it are still resident."""
    root = psutil.Process(engine.data_pid())
    procs = [root, *root.children(recursive=True)]
    for proc in procs:
        page_out(proc.pid, engine.data_marker())
    os.sync()
    with open("/proc/sys/vm/drop_caches", "w") as f:
        f.write("3")
    return sum(resident_data_bytes(proc.pid, engine.data_marker()) for proc in procs)


def block_device(path):
    """The /proc/diskstats name of the device that holds path."""
    st_dev = os.stat(path).st_dev
    return os.path.basename(os.readlink(f"/sys/dev/block/{os.major(st_dev)}:{os.minor(st_dev)}"))


def disk_reads(device):
    for line in open("/proc/diskstats"):
        fields = line.split()
        if fields[2] == device:
            return int(fields[3])
    raise LookupError(device)


def percentiles(times):
    times = sorted(times)
    return statistics.median(times), times[int(0.95 * len(times))]


def evaluate(engine, judgments, device):
    queries = [(terms(q), rels) for q, rels in judgments.items()]
    scores = [ndcg(engine.search(t), rels) if t else 0.0 for t, rels in queries]
    searchable = [t for t, _ in queries if t]
    warm = []
    for t in searchable:
        start = time.perf_counter()
        engine.search(t)
        warm.append((time.perf_counter() - start) * 1000)
    cold, reads, resident = [], [], []
    for t in random.Random(0).sample(searchable, COLD_QUERIES):
        resident.append(make_cold(engine))
        before = disk_reads(device)
        start = time.perf_counter()
        engine.search(t)
        cold.append((time.perf_counter() - start) * 1000)
        reads.append(disk_reads(device) - before)
    warm_p50, warm_p95 = percentiles(warm)
    cold_p50, cold_p95 = percentiles(cold)
    return dict(
        ndcg=statistics.mean(scores),
        warm_p50_ms=warm_p50,
        warm_p95_ms=warm_p95,
        cold_p50_ms=cold_p50,
        cold_p95_ms=cold_p95,
        cold_reads_per_query=statistics.mean(reads),
        resident_after_evict_bytes=statistics.mean(resident),
    )


class Tantivy:
    name = "tantivy BM25"

    def __init__(self, threads=1):
        self.threads = threads
        self.name = f"tantivy BM25, {threads} indexing thread(s)"

    def build(self, docs, work):
        shutil.rmtree(work, ignore_errors=True)
        os.makedirs(work)
        sb = tantivy.SchemaBuilder()
        for field in ("title", "urltext", "extract"):
            sb.add_text_field(field, stored=field != "urltext", index_option="freq")
        sb.add_text_field("url", stored=True, tokenizer_name="raw", index_option="basic")
        self.index = tantivy.Index(sb.build(), path=work)
        # One thread with a large heap writes one segment, like the single-segment merges of the other engines;
        # tantivy-py has no explicit merge. More threads index faster but leave several segments.
        writer = self.index.writer(heap_size=4_000_000_000, num_threads=self.threads)
        for d in docs:
            writer.add_document(
                tantivy.Document(title=d["title"], url=d["url"], urltext=d["urltext"], extract=d["extract"])
            )
        writer.commit()
        writer.wait_merging_threads()
        self.index.reload()
        self.searcher = self.index.searcher()
        self.segments = self.searcher.num_segments
        self.work = work

    def data_pid(self):
        return os.getpid()

    def data_marker(self):
        return self.work

    def size(self):
        return du(self.work)

    def search(self, t):
        query = self.index.parse_query(" ".join(t), ["title", "urltext", "extract"])
        hits = self.searcher.search(query, K).hits
        return [self.searcher.doc(a)["url"][0] for _, a in hits]

    def ram(self):
        return None

    def close(self):
        pass


class Pisa:
    name = "PISA BM25 (+ zstd block store)"

    def build(self, docs, work):
        shutil.rmtree(work, ignore_errors=True)
        self.work = work
        index = pyterrier_pisa.PisaIndex(work, stemmer="none", stops="none", threads=4)
        index.index(
            {"docno": str(i), "text": f"{d['title']} {d['urltext']} {d['extract']}"} for i, d in enumerate(docs)
        )
        self.retriever = index.bm25(num_results=K)
        self.store = BlockStore(docs, f"{work}/docstore.zst")

    def data_pid(self):
        return os.getpid()

    def data_marker(self):
        return self.work

    def size(self):
        return du(self.work)

    def search(self, t):
        return [self.store.get(int(n))[1] for n in self.retriever.search(" ".join(t))["docno"]]

    def ram(self):
        return None

    def close(self):
        os.close(self.store.fd)


class Xapian:
    name = "Xapian BM25"

    def build(self, docs, work):
        shutil.rmtree(work, ignore_errors=True)
        staging = f"{work}-staging"
        shutil.rmtree(staging, ignore_errors=True)
        db = xapian.WritableDatabase(staging, xapian.DB_CREATE_OR_OVERWRITE)
        generator = xapian.TermGenerator()
        for i, d in enumerate(docs):
            doc = xapian.Document()
            generator.set_document(doc)
            for field in ("title", "urltext", "extract"):
                generator.index_text_without_positions(d[field])
            doc.set_data(json.dumps([d["title"], d["url"], d["extract"]]))
            db.add_document(doc)
            if i % 100_000 == 0:
                db.commit()
        db.commit()
        db.compact(work)
        db.close()
        shutil.rmtree(staging)
        self.work = work
        self.enquire = xapian.Enquire(xapian.Database(work))

    def data_pid(self):
        return os.getpid()

    def data_marker(self):
        return self.work

    def size(self):
        return du(self.work)

    def search(self, t):
        self.enquire.set_query(xapian.Query(xapian.Query.OP_OR, t))
        return [json.loads(m.document.get_data())[1] for m in self.enquire.get_mset(0, K)]

    def ram(self):
        return None

    def close(self):
        pass


class Postgres:
    name = "Postgres GIN + ts_rank"

    def build(self, docs, work):
        self.conn = psycopg2.connect(os.environ["PG_DSN"])
        self.conn.autocommit = True
        cur = self.cur = self.conn.cursor()
        cur.execute("drop table if exists fts_docs")
        cur.execute("drop type if exists fts_input")
        cur.execute("create type fts_input as (id int, title text, url text, urltext text, extract text)")
        cur.execute("create table fts_docs(id int primary key, title text, url text, extract text, tsv tsvector)")
        insert = (
            "insert into fts_docs select id, title, url, extract, "
            "setweight(to_tsvector('simple', title), 'A') || setweight(to_tsvector('simple', urltext), 'B') "
            "|| to_tsvector('simple', extract) from json_populate_recordset(null::fts_input, %s)"
        )
        for start in range(0, len(docs), 5000):
            batch = [dict(id=start + i, **d) for i, d in enumerate(docs[start : start + 5000])]
            cur.execute(insert, (json.dumps(batch),))
        cur.execute("create index fts_docs_tsv on fts_docs using gin(tsv)")
        cur.execute("vacuum analyze fts_docs")

    def data_pid(self):
        return os.getpid()

    def data_marker(self):
        return "postgres reads through shared_buffers, not mmap"

    def size(self):
        self.cur.execute("select pg_total_relation_size('fts_docs')")
        return self.cur.fetchone()[0]

    def search(self, t):
        self.cur.execute(
            "select title, url, extract from fts_docs, to_tsquery('simple', %s) q "
            "where tsv @@ q order by ts_rank(tsv, q) desc limit %s",
            (" | ".join(t), K),
        )
        return [url for _, url, _ in self.cur.fetchall()]

    def ram(self):
        return None

    def close(self):
        if hasattr(self, "cur"):
            self.cur.execute("drop table if exists fts_docs")
            self.conn.close()


class Meilisearch:
    name = "Meilisearch"

    def __init__(self, matching_strategy="last"):
        self.matching_strategy = matching_strategy
        self.name = f"Meilisearch, matchingStrategy={matching_strategy}"

    def build(self, docs, work):
        shutil.rmtree(work, ignore_errors=True)
        self.work = work
        self.server = subprocess.Popen(
            [os.environ["MEILISEARCH_BIN"], "--db-path", work, "--http-addr", "127.0.0.1:7700", "--no-analytics"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        wait_for("http://127.0.0.1:7700/health")
        assert_running(self.server)
        client = meilisearch.Client("http://127.0.0.1:7700")
        client.wait_for_task(client.create_index("docs", {"primaryKey": "id"}).task_uid)
        self.index = client.index("docs")
        settings = {
            "searchableAttributes": ["title", "urltext", "extract"],
            "displayedAttributes": ["title", "url", "extract"],
        }
        client.wait_for_task(self.index.update_settings(settings).task_uid)
        tasks = [
            self.index.add_documents(
                [dict(id=start + i, **d) for i, d in enumerate(docs[start : start + 20000])]
            ).task_uid
            for start in range(0, len(docs), 20000)
        ]
        for uid in tasks:
            task = client.wait_for_task(uid, timeout_in_ms=24 * 3_600_000, interval_in_ms=1000)
            assert task.status == "succeeded", task

    def data_pid(self):
        return self.server.pid

    def data_marker(self):
        return self.work

    def size(self):
        return du(self.work)

    def ram(self):
        return tree_rss(self.server.pid)

    def search(self, t):
        hits = self.index.search(" ".join(t), {"limit": K, "matchingStrategy": self.matching_strategy})["hits"]
        return [h["url"] for h in hits]

    def close(self):
        self.server.terminate()
        self.server.wait()


class Elasticsearch:
    name = "Elasticsearch BM25"

    def build(self, docs, work):
        shutil.rmtree(work, ignore_errors=True)
        os.makedirs(work)
        user = os.environ["ES_USER"]
        shutil.chown(work, user)
        self.work = work
        home = os.environ["ELASTICSEARCH_HOME"]
        settings = ["discovery.type=single-node", "xpack.security.enabled=false", f"path.data={work}",
                    f"path.logs={work}", "http.port=9200", "xpack.ml.enabled=false"]  # fmt: skip
        command = ["runuser", "-u", user, "--", f"{home}/bin/elasticsearch"] + [a for s in settings for a in ("-E", s)]
        env = {**os.environ, "ES_JAVA_OPTS": "-Xms2g -Xmx2g"}
        self.server = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
        wait_for("http://127.0.0.1:9200/_cluster/health")
        assert_running(self.server)
        self.es = es = ElasticsearchClient("http://127.0.0.1:9200", request_timeout=3600)
        es.indices.create(
            index="docs",
            settings={
                "number_of_shards": 1,
                "number_of_replicas": 0,
                "refresh_interval": "-1",
                "codec": "best_compression",
            },
            mappings={
                "_source": {"excludes": ["urltext"]},
                "properties": {
                    "title": {"type": "text", "index_options": "freqs"},
                    "url": {"type": "keyword", "index": False, "doc_values": False},
                    "urltext": {"type": "text", "index_options": "freqs"},
                    "extract": {"type": "text", "index_options": "freqs"},
                },
            },
        )
        elasticsearch_helpers.bulk(
            es, ({"_index": "docs", "_id": i, "_source": d} for i, d in enumerate(docs)), chunk_size=5000
        )
        es.indices.refresh(index="docs")
        es.indices.forcemerge(index="docs", max_num_segments=1)
        # Without a flush, the pre-merge segments stay on disk and in the store size.
        es.indices.flush(index="docs")
        es.indices.refresh(index="docs")
        segments = es.indices.stats(index="docs", metric="segments")["indices"]["docs"]["primaries"]["segments"]
        assert segments["count"] == 1, segments

    def data_pid(self):
        return self.server.pid

    def data_marker(self):
        return self.work

    def size(self):
        # Merged-away segment files are deleted asynchronously, so wait for the store size to settle.
        sizes = []
        while len(sizes) < 3 or len(set(sizes[-3:])) > 1:
            time.sleep(5)
            sizes.append(self.es.indices.stats(index="docs")["indices"]["docs"]["primaries"]["store"]["size_in_bytes"])
        return sizes[-1]

    def ram(self):
        return tree_rss(self.server.pid)

    def search(self, t):
        query = {
            "multi_match": {"query": " ".join(t), "fields": ["title", "urltext", "extract"], "type": "most_fields"}
        }
        hits = self.es.search(
            index="docs", size=K, request_cache=False, source=["title", "url", "extract"], query=query
        )
        return [h["_source"]["url"] for h in hits["hits"]["hits"]]

    def close(self):
        self.server.terminate()
        self.server.wait()


class Manticore:
    name = "Manticore BM25"

    def build(self, docs, work):
        subprocess.run(["docker", "rm", "-f", "manticore"], capture_output=True)
        shutil.rmtree(work, ignore_errors=True)
        os.makedirs(work)
        os.chmod(work, 0o777)
        self.work = work
        image = "manticoresearch/manticore:latest"
        subprocess.run(["docker", "run", "-d", "--name", "manticore", "--network", "host", "-v", f"{work}:/var/lib/manticore", image],
                       check=True, capture_output=True)  # fmt: skip
        deadline = time.time() + 300
        while True:
            try:
                self.db = pymysql.connect(host="127.0.0.1", port=9306, autocommit=True)
                break
            except pymysql.err.OperationalError:
                if time.time() > deadline:
                    raise
                time.sleep(1)
        cur = self.cur = self.db.cursor()
        # hitless_words='all' drops term positions, as the other engines do where they can. Without positions
        # the default proximity_bm25 ranker has nothing to add, so search() ranks by BM25F, which needs the
        # field lengths. (The built-in "bm25" ranker is a cruder estimate: NDCG@10 0.544 against 0.609 at 64k.)
        cur.execute(
            "create table docs(title text, urltext text indexed, extract text, url string) "
            "hitless_words='all' index_field_lengths='1'"
        )
        insert = "insert into docs(id, title, urltext, extract, url) values (%s, %s, %s, %s, %s)"
        for start in range(0, len(docs), 5000):
            batch = docs[start : start + 5000]
            cur.executemany(
                insert, [(start + i + 1, d["title"], d["urltext"], d["extract"], d["url"]) for i, d in enumerate(batch)]
            )
        cur.execute("flush ramchunk docs")
        cur.execute("optimize table docs option cutoff=1, sync=1")

    def data_pid(self):
        return docker_pid("manticore")

    def data_marker(self):
        return "/var/lib/manticore"

    def size(self):
        return du(f"{self.work}/docs")

    def ram(self):
        return tree_rss(docker_pid("manticore"))

    def search(self, t):
        self.cur.execute(
            "select title, url, extract from docs where match(%s) limit %s option ranker=expr('10000*bm25f(1.2,0.75)')",
            (" | ".join(t), K),
        )
        return [url for _, url, _ in self.cur.fetchall()]

    def close(self):
        # Also runs after a failed build, so the container may not exist and the connection may not be open.
        if hasattr(self, "db"):
            self.db.close()
        subprocess.run(["docker", "rm", "-f", "manticore"], capture_output=True)


class Vespa:
    name = "Vespa BM25"

    def build(self, docs, work):
        subprocess.run(["docker", "rm", "-f", "vespa"], capture_output=True)
        shutil.rmtree(work, ignore_errors=True)
        os.makedirs(work)
        os.chmod(work, 0o777)
        subprocess.run(["docker", "run", "-d", "--name", "vespa", "--hostname", "vespa-container", "-p", "8080:8080",
                        "-p", "19071:19071", "-v", f"{work}:/feed", "vespaengine/vespa:latest"],
                       check=True, capture_output=True)  # fmt: skip
        wait_for("http://127.0.0.1:19071/state/v1/health")
        app = shutil.make_archive(f"{work}/app", "zip", f"{HERE}/vespa_app")
        with open(app, "rb") as f:
            response = requests.post(
                "http://127.0.0.1:19071/application/v2/tenant/default/prepareandactivate",
                data=f,
                headers={"Content-Type": "application/zip"},
            )
        response.raise_for_status()
        wait_for("http://127.0.0.1:8080/state/v1/health")
        with open(f"{work}/feed.jsonl", "w") as f:
            for i, d in enumerate(docs):
                f.write(json.dumps({"put": f"id:doc:doc::{i}", "fields": d}) + "\n")
        feed = subprocess.run(
            ["docker", "exec", "vespa", "vespa", "feed", "/feed/feed.jsonl"], check=True, capture_output=True
        )
        stats = json.loads(feed.stdout)
        # Vespa rejects a handful of documents with control characters in their text; allow one in 10,000.
        assert stats["feeder.ok.count"] >= 0.9999 * len(docs), stats
        os.remove(f"{work}/feed.jsonl")
        # Write the memory index to disk, so size() counts the index as it would be stored.
        subprocess.run(
            ["docker", "exec", "vespa", "vespa-proton-cmd", "--local", "triggerFlush"], check=True, capture_output=True
        )
        self.session = requests.Session()

    def data_pid(self):
        return docker_pid("vespa")

    def data_marker(self):
        return "/opt/vespa/var/db"

    def size(self):
        out = subprocess.run(["docker", "exec", "vespa", "du", "-sB1", "/opt/vespa/var/db/vespa/search"],
                             capture_output=True, text=True, check=True).stdout  # fmt: skip
        return int(out.split()[0])

    def ram(self):
        return tree_rss(docker_pid("vespa"))

    def search(self, t):
        params = {
            "yql": "select title, url, extract from doc where userQuery()",
            "query": " ".join(t),
            "type": "any",
            "ranking": "bm25",
            "hits": K,
            "timeout": "10s",
        }
        response = self.session.get("http://127.0.0.1:8080/search/", params=params)
        response.raise_for_status()
        root = response.json()["root"]
        assert "errors" not in root, root["errors"]
        assert root["coverage"]["full"], root["coverage"]
        # A query that matches nothing has no "children".
        hits = root["children"] if root["fields"]["totalCount"] else []
        return [h["fields"]["url"] for h in hits]

    def close(self):
        # Also runs after a failed build, so the container may not exist.
        subprocess.run(["docker", "rm", "-f", "vespa"], capture_output=True)


ENGINES = {
    "tantivy": Tantivy,
    "tantivy-4threads": lambda: Tantivy(threads=4),
    "pisa": Pisa,
    "xapian": Xapian,
    "postgres": Postgres,
    "meilisearch": Meilisearch,
    "meilisearch-frequency": lambda: Meilisearch("frequency"),
    "elasticsearch": Elasticsearch,
    "manticore": Manticore,
    "vespa": Vespa,
}


def main():
    corpus, n, names = sys.argv[1], int(sys.argv[3]), sys.argv[4].split(",")
    # Absolute, because data_marker() matches it against the paths in /proc/PID/maps.
    out = os.path.abspath(sys.argv[2])
    os.makedirs(out, exist_ok=True)
    device = block_device(out)
    with open(f"{corpus}/corpus.jsonl") as f:
        docs = [json.loads(line) for _, line in zip(range(n), f)]
    assert len(docs) == n, f"corpus has only {len(docs)} docs"
    judgments = json.load(open(f"{corpus}/judgments.json"))
    for name in names:
        engine = ENGINES[name]()
        try:
            start = time.time()
            engine.build(docs, f"{out}/{name}-{n}")
            build_s = time.time() - start
            size = engine.size()
            row = dict(engine=name, system=engine.name, docs=n, bytes=size, bytes_per_doc=size / n, build_s=build_s)
            row.update(evaluate(engine, judgments, device))
            row["ram_bytes"] = engine.ram()
            if isinstance(engine, Tantivy):
                row["segments"] = engine.segments
        finally:
            engine.close()
        shutil.rmtree(f"{out}/{name}-{n}", ignore_errors=True)
        print(json.dumps(row), flush=True)
        with open(f"{out}/alternatives.jsonl", "a") as f:
            f.write(json.dumps(row) + "\n")


if __name__ == "__main__":
    main()
