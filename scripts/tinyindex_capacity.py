"""Simulate TinyIndex page capacity policies on the pass-3 benchmark.

Builds the 4 KB pages of a TinyIndex of a given number of pages in memory, packing each
with the real page packer (mwmbl_rank.pack_index_page), and retrieves and ranks the 849
pass-3 queries against it. Each arm varies one of:

- which terms a document is filed under (``terms``);
- the order a page keeps its documents in, which decides what is evicted (``order``);
- which pages a term's documents go to (``place``);
- what each copy stores (``payload``).

The corpus is every judged pool candidate plus the dev index's documents as distractors.

    uv run python scripts/tinyindex_capacity.py --pages 8192 --arms baseline,impact
"""

import json
import math
import os
import pickle
import random
import re
import sys
import time
from argparse import ArgumentParser
from collections import Counter, defaultdict
from multiprocessing import Pool
from pathlib import Path
from urllib.parse import unquote

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "mwmbl.settings_dev")
import django  # noqa: E402

django.setup()

import csv  # noqa: E402

import mmh3  # noqa: E402
import numpy as np  # noqa: E402
import xgboost  # noqa: E402
import zstandard  # noqa: E402
from django.conf import settings  # noqa: E402

from mwmbl.indexer.index import STOPWORDS, prepare_url_for_tokenizing, tokenize_document  # noqa: E402
from mwmbl.rankeval.evaluation.evaluate_ranker import DummyCompleter  # noqa: E402
from mwmbl.tinysearchengine.indexer import Document, TinyIndex, cleaned_document  # noqa: E402
from mwmbl.tinysearchengine.ltr import RustXGBPipeline  # noqa: E402
from mwmbl.tinysearchengine.ltr_rank import LTRRanker  # noqa: E402
from mwmbl.tinysearchengine.mmr_rank import MMRRanker  # noqa: E402
from mwmbl.tinysearchengine.rank import HeuristicRanker, Retrieval, get_domain_score, score_result  # noqa: E402
from mwmbl.tokenizer import get_bigrams, tokenize  # noqa: E402
from mwmbl_rank import pack_index_page  # noqa: E402

RELABEL = Path("devdata/llm_relabel")
DEV_INDEX = Path("devdata/index-v2.tinysearch")
AUTOCOMPLETE_QUERIES = Path("devdata/rankeval/queries.csv")
# A posting: an 8-byte URL hash, a byte of field bits and position, a byte of quantised
# impact. A page holds this many after a small header.
POSTING_BYTES = 10
PAGE_HEADER_BYTES = 16
POSTINGS_PER_PAGE = (4096 - PAGE_HEADER_BYTES) // POSTING_BYTES
# Bits of the posting's second byte: which fields hold the term, a position bucket, a quality bucket.
FIELD_BITS = {"title": 1, "url": 2, "extract": 4}
POSITION_EDGES = [1, 3, 8]
# Key spaces for the packed codecs: a URL hash truncated to 40 bits (a 0.07% chance that a
# given key also names another of 790M documents), or a dense doc ID for 790M documents.
HASH40_UNIVERSE = 2**40
DENSE_UNIVERSE = 2**30
# Query-likelihood smoothing: pseudo-counts given to the corpus distribution.
QLM_MU = 10_000
PAGE_SIZE = 4096
CACHE = Path("devdata/tinyindex_capacity")
FIELD_WEIGHTS = {"title": 3.0, "url": 2.0, "extract": 1.0}
# Bot walls, error pages and parked domains: #454 found these concentrated in the evicted pages.
JUNK_PATTERN = re.compile(
    r"\b(403 forbidden|404 not found|page not found|access denied|just a moment|attention required"
    r"|are you a robot|enable javascript|captcha|verify you are human|domain (is )?for sale"
    r"|this site can.t be reached|error 50[0-9]|service unavailable|too many requests)\b",
    re.IGNORECASE,
)


# --- corpus -------------------------------------------------------------------------


def load_corpus():
    cache_path = CACHE / "corpus.pkl"
    if cache_path.exists():
        return pickle.loads(cache_path.read_bytes())
    queries = [json.loads(line)["query"] for line in open(RELABEL / "pass1_intents.jsonl")]
    judgments = defaultdict(dict)
    for line in open(RELABEL / "pass3_judgments.jsonl"):
        judgment = json.loads(line)
        judgments[judgment["query"]][judgment["url"]] = judgment["relevance"]
    docs_by_url = {}
    for line in open(RELABEL / "pass2_pool.jsonl"):
        for candidate in json.loads(line)["candidates"]:
            if candidate["url"] not in docs_by_url:
                document = Document(candidate["title"], candidate["url"], candidate["extract"])
                docs_by_url[candidate["url"]] = cleaned_document(document)
    num_pool = len(docs_by_url)
    with TinyIndex(Document, str(DEV_INDEX)) as index:
        for page_index in range(index.num_pages):
            for document in index.get_page(page_index):
                if document.url not in docs_by_url:
                    plain = Document(document.title, document.url, document.extract)
                    docs_by_url[document.url] = cleaned_document(plain)
    docs = list(docs_by_url.values())
    print(f"Corpus: {len(docs)} docs, {num_pool} from the pool", file=sys.stderr)
    corpus = {"queries": queries, "judgments": dict(judgments), "docs": docs}
    CACHE.mkdir(parents=True, exist_ok=True)
    cache_path.write_bytes(pickle.dumps(corpus))
    return corpus


def field_tokens(doc: Document) -> dict[str, list[str]]:
    return {
        "title": tokenize(doc.title),
        "url": tokenize(prepare_url_for_tokenizing(unquote(doc.url))),
        "extract": tokenize(doc.extract),
    }


# --- term selection -----------------------------------------------------------------


def terms_current(doc: Document, _stats) -> list[str]:
    return tokenize_document(doc.url, doc.title, doc.extract, None).tokens


def candidate_terms(fields: dict[str, list[str]]) -> dict[str, str]:
    """Each unigram and adjacent bigram of each field, with the best field it occurs in."""
    best_field = {}
    for field in ["extract", "url", "title"]:
        tokens = fields[field]
        for term in tokens + get_bigrams(len(tokens), tokens):
            best_field[term] = field
    return best_field


def terms_tfidf(doc: Document, stats, num_terms: int = 10) -> list[str]:
    """The top terms by IDF x field weight. Stop words only go in as part of a bigram."""
    best_field = candidate_terms(field_tokens(doc))
    scored = [
        (stats["idf"][term] * FIELD_WEIGHTS[field], term) for term, field in best_field.items() if term not in STOPWORDS
    ]
    scored.sort(reverse=True)
    return [term for _, term in scored[:num_terms]]


def terms_tfidf20(doc: Document, stats) -> list[str]:
    return terms_tfidf(doc, stats, num_terms=20)


def query_model(eval_queries):
    """Unigram and bigram counts over the autocomplete suggestions and their seeds.

    Any row whose seed is an eval query, or whose suggestion contains one, is dropped, so
    the model never sees the queries it is scored on."""
    held_out = {" ".join(tokenize(query)) for query in eval_queries}
    strings = set()
    for row in csv.DictReader(open(AUTOCOMPLETE_QUERIES)):
        seed = " ".join(tokenize(row["query"]))
        suggestion = " ".join(tokenize(row["suggestion"]))
        padded = f" {suggestion} "
        if seed in held_out or any(f" {query} " in padded for query in held_out):
            continue
        strings |= {seed, suggestion}
    counts = Counter()
    for string in strings:
        tokens = string.split()
        counts.update(tokens)
        counts.update(get_bigrams(len(tokens), tokens))
    totals = {1: 0, 2: 0}
    for term, count in counts.items():
        totals[len(term.split()) if " " in term else 1] += count
    return {"counts": counts, "totals": totals, "strings": len(strings)}


def query_likelihood(term: str, qlm, stats) -> float:
    """P(term appears in a query), smoothed towards the term's share of the corpus."""
    order = 2 if " " in term else 1
    corpus_share = stats["df"].get(term, 1) / stats["df_total"][order]
    count = qlm["counts"].get(term, 0)
    return (count + QLM_MU * corpus_share) / (qlm["totals"][order] + QLM_MU)


def terms_qlm(doc: Document, stats, power: float, num_terms: int = 10) -> list[str]:
    """The top terms by P(term in a query)^power x IDF x field weight."""
    best_field = candidate_terms(field_tokens(doc))
    scored = [
        (query_likelihood(term, stats["qlm"], stats) ** power * stats["idf"][term] * FIELD_WEIGHTS[field], term)
        for term, field in best_field.items()
        if term not in STOPWORDS
    ]
    scored.sort(reverse=True)
    return [term for _, term in scored[:num_terms]]


TERM_SELECTORS = {
    "current": terms_current,
    "tfidf10": terms_tfidf,
    "tfidf20": terms_tfidf20,
    "qlm10": lambda doc, stats: terms_qlm(doc, stats, power=1.0),
    "qlm10_half": lambda doc, stats: terms_qlm(doc, stats, power=0.5),
    "qlm20_half": lambda doc, stats: terms_qlm(doc, stats, power=0.5, num_terms=20),
}


def corpus_stats(docs):
    cache_path = CACHE / "stats.pkl"
    if cache_path.exists():
        return pickle.loads(cache_path.read_bytes())
    df = Counter()
    field_lengths = defaultdict(list)
    for doc in docs:
        fields = field_tokens(doc)
        df.update(candidate_terms(fields).keys())
        for field, tokens in fields.items():
            field_lengths[field].append(len(tokens))
    num_docs = len(docs)
    idf = defaultdict(lambda: math.log(num_docs))
    idf.update({term: math.log(num_docs / count) for term, count in df.items()})
    df_total = {1: 0, 2: 0}
    for term, count in df.items():
        df_total[2 if " " in term else 1] += count
    stats = {
        "df": dict(df),
        "df_total": df_total,
        "idf": dict(idf),
        "avg_length": {field: sum(lengths) / len(lengths) for field, lengths in field_lengths.items()},
    }
    cache_path.write_bytes(pickle.dumps(stats))
    return stats


# --- per-copy scores, which decide eviction -----------------------------------------


def heuristic_scores(args):
    """What sort_documents ranks a term's documents by today."""
    pairs, docs = args
    return [score_result(term.split(), docs[doc_id], True) for term, doc_id in pairs]


def quality_prior(doc: Document) -> float:
    junk = JUNK_PATTERN.search(doc.title) or JUNK_PATTERN.search(doc.extract[:200])
    if junk:
        return 0.05
    prior = 1.0 + get_domain_score(doc.url)
    if not doc.extract.strip():
        prior *= 0.5
    return prior


def impact_score(term: str, doc: Document, stats) -> float:
    """BM25 with tf = 1 summed over the fields that hold the term, times a quality prior.

    It depends only on the document and the term, so it can be computed once at indexing
    time and stored with the copy, and a page can be ordered without re-ranking."""
    fields = field_tokens(doc)
    term_tokens = term.split()
    score = 0.0
    for field, tokens in fields.items():
        if len(term_tokens) == 1:
            present = term in tokens
        else:
            present = term in get_bigrams(len(tokens), tokens)
        if present:
            length_ratio = len(tokens) / stats["avg_length"][field]
            score += FIELD_WEIGHTS[field] * 2.2 / (1.0 + 1.2 * (0.25 + 0.75 * length_ratio))
    return score * quality_prior(doc)


def posting_meta(term: str, doc: Document) -> int:
    """The posting's second byte: field bits (3), first-position bucket (2), quality bucket (3).

    The position is the term's first token position in the highest-weighted field holding it."""
    fields = field_tokens(doc)
    term_tokens = term.split()
    field_bits = 0
    position = None
    for field in ["title", "url", "extract"]:
        tokens = fields[field]
        sequence = tokens if len(term_tokens) == 1 else get_bigrams(len(tokens), tokens)
        if term in sequence:
            field_bits |= FIELD_BITS[field]
            if position is None:
                position = sequence.index(term)
    position_bucket = sum(position >= edge for edge in POSITION_EDGES) if position is not None else 3
    return field_bits | position_bucket << 3 | quality_bucket(doc) << 5


def quality_bucket(doc: Document) -> int:
    """quality_prior in 3 bits: 0 for junk, 1-7 across its [0.5, 2] range otherwise."""
    prior = quality_prior(doc)
    if prior < 0.5:
        return 0
    return 1 + min(6, int((prior - 0.5) / 1.5 * 7))


def get_meta(docs, doc_terms, terms_kind):
    cache_path = CACHE / f"meta-{terms_kind}.pkl"
    if cache_path.exists():
        return pickle.loads(cache_path.read_bytes())
    meta = {
        (term, doc_id): posting_meta(term, docs[doc_id]) for doc_id, terms in enumerate(doc_terms) for term in terms
    }
    cache_path.write_bytes(pickle.dumps(meta))
    return meta


# --- posting page codecs ------------------------------------------------------------
#
# Each returns how many of a page's postings, taken in priority order, fit in 4 KB. A page
# must say which term each posting belongs to, so every codec but "fixed10" (the earlier,
# optimistic count) pays for a header per term group on the page.


def elias_fano_bits(count: int, universe: int) -> int:
    """Bits to store `count` sorted keys from [0, universe)."""
    return count * (2 + max(0, int(math.log2(universe / count))))


def gamma_bits(count: int) -> int:
    return 2 * int(math.log2(count)) + 1


def fit_incremental(kept, group_bits, posting_bits):
    """The longest prefix of `kept` that fits, for a codec whose size is a sum over groups."""
    budget = (PAGE_SIZE - PAGE_HEADER_BYTES) * 8
    group_sizes = Counter()
    total = 0
    for num_fit, (term, _) in enumerate(kept):
        size = group_sizes[term]
        total += group_bits(size + 1) - (group_bits(size) if size else 0) + posting_bits
        if total > budget:
            return num_fit
        group_sizes[term] = size + 1
    return len(kept)


def fit_zstd(kept, url_hashes, meta, impacts):
    """Real bytes: column-wise groups sorted by term hash, keys sorted within a group, zstd."""
    compressor = zstandard.ZstdCompressor(level=9)
    budget = PAGE_SIZE - PAGE_HEADER_BYTES

    def encoded_size(prefix):
        groups = defaultdict(list)
        for term, doc_id in prefix:
            groups[mmh3.hash(term, signed=False)].append(
                (url_hashes[doc_id], meta[(term, doc_id)], impacts[(term, doc_id)])
            )
        term_hashes = sorted(groups)
        rows = [row for term_hash in term_hashes for row in sorted(groups[term_hash])]
        columns = [
            np.array(term_hashes, dtype="<u4").tobytes(),
            np.array([len(groups[term_hash]) for term_hash in term_hashes], dtype="<u2").tobytes(),
            np.array([row[0] for row in rows], dtype="<u8").tobytes(),
            bytes(row[1] for row in rows),
            bytes(row[2] for row in rows),
        ]
        return len(compressor.compress(b"".join(columns)))

    if encoded_size(kept) <= budget:
        return len(kept)
    low, high = 0, len(kept)
    while high - low > 1:
        middle = (low + high) // 2
        if encoded_size(kept[:middle]) <= budget:
            low = middle
        else:
            high = middle
    return low


def fit_fingerprinted(kept, bits_for):
    """The other layout: no term headers, a 16-bit term fingerprint in every posting.

    A crowded page holds about one posting per term, where a header per term costs more than
    a fingerprint per posting. A query term matches another term's fingerprint on a page
    with ~300 terms 0.5% of the time; the simulation ignores those false matches."""
    budget = (PAGE_SIZE - PAGE_HEADER_BYTES) * 8
    num_fit = len(kept)
    while num_fit and bits_for(num_fit) > budget:
        num_fit -= 1
    return num_fit


def best_layout(group_bits, posting_bits, fingerprinted_bits):
    """A page uses whichever layout fits more of its postings, flagged in its header."""

    def fit(kept, **_):
        return max(fit_incremental(kept, group_bits, posting_bits), fit_fingerprinted(kept, fingerprinted_bits))

    return fit


def packed(universe):
    # Grouped: a 24-bit term fingerprint and a gamma-coded count per group, Elias-Fano coded
    # keys per group. Fingerprinted: Elias-Fano over (fingerprint, key) for the whole page.
    # Either way 16 bits of field, position, quality and impact per posting.
    return best_layout(
        lambda n: 24 + gamma_bits(n) + elias_fano_bits(n, universe),
        16,
        lambda n: elias_fano_bits(n, 2**16 * universe) + 16 * n,
    )


CODECS = {
    # 10 bytes per posting, no way to tell terms apart: the earlier experiment's count.
    "fixed10": lambda kept, **_: min(len(kept), POSTINGS_PER_PAGE),
    # 10-byte postings with a 4-byte term hash and a 1-byte count per term group, or
    # 12-byte postings that carry a 2-byte term fingerprint.
    "fixed": best_layout(lambda n: 5 * 8, 10 * 8, lambda n: 12 * 8 * n),
    # The grouped fixed layout's bytes, column-wise, compressed with zstd.
    "zstd": lambda kept, url_hashes, meta, impacts: fit_zstd(kept, url_hashes, meta, impacts),
    "packed40": packed(HASH40_UNIVERSE),
    "packed_dense": packed(DENSE_UNIVERSE),
}


# --- building pages -----------------------------------------------------------------


def page_of(key: str, num_pages: int) -> int:
    return mmh3.hash(key, signed=False) % num_pages


class Placement:
    """Which pages each term's copies may go on, and which a lookup of the term reads."""

    def __init__(self, kind: str, num_pages: int, term_counts: Counter, docs_per_page: int, max_pages: int):
        self.kind = kind
        self.num_pages = num_pages
        self.load = Counter()
        self.term_pages = {}
        if kind == "multi":
            for term, count in term_counts.items():
                num_term_pages = min(max_pages, math.ceil(count / docs_per_page))
                if num_term_pages > 1:
                    self.term_pages[term] = num_term_pages

    def lookup_pages(self, term: str) -> list[int]:
        if self.kind == "two_choice":
            return sorted({page_of(term, self.num_pages), page_of(term + "\x01", self.num_pages)})
        num_term_pages = self.term_pages.get(term, 1)
        keys = [term] + [f"{term}\x00{i}" for i in range(1, num_term_pages)]
        return sorted({page_of(key, self.num_pages) for key in keys})

    def place(self, term: str, url: str) -> int:
        pages = self.lookup_pages(term)
        if self.kind == "two_choice":
            page = min(pages, key=lambda candidate: self.load[candidate])
        else:
            page = pages[mmh3.hash(url, signed=False) % len(pages)]
        self.load[page] += 1
        return page


def payload(doc: Document, term: str, kind: str) -> tuple:
    extract = {"full": doc.extract, "none": "", "none_nofetch": "", "short": doc.extract[:80]}[kind]
    return Document(doc.title, doc.url, extract, term=term).as_tuple()


def order_page(entries, scores):
    """sort_documents' order: each term's copies best first, then interleaved by rank, so
    every term on a shared page keeps its best before any term keeps its second best.
    Then combine_documents' rule that a page holds a URL or a title once."""
    by_term = defaultdict(list)
    for term, doc_id in entries:
        by_term[term].append(doc_id)
    ranked = []
    for term_order, (term, doc_ids) in enumerate(by_term.items()):
        doc_ids.sort(key=lambda doc_id: -scores[(term, doc_id)])
        ranked += [(rank, term_order, term, doc_id) for rank, doc_id in enumerate(doc_ids)]
    ranked.sort()
    return [(term, doc_id) for _, _, term, doc_id in ranked]


def build(docs, doc_terms, scores, placement: Placement, payload_kind: str, seed: int = 0, codec=None):
    arrival = list(range(len(docs)))
    random.Random(seed).shuffle(arrival)
    page_entries = defaultdict(list)
    for doc_id in arrival:
        for term in doc_terms[doc_id]:
            page_entries[placement.place(term, docs[doc_id].url)].append((term, doc_id))

    pages = {}
    for page_index, entries in page_entries.items():
        ordered = order_page(entries, scores)
        seen_urls, seen_titles, kept = set(), set(), []
        for term, doc_id in ordered:
            doc = docs[doc_id]
            if payload_kind == "postings":
                # A posting list holds a document once per term; nothing else is deduplicated.
                kept.append((term, doc_id))
                continue
            if doc.url in seen_urls or doc.title in seen_titles:
                continue
            seen_urls.add(doc.url)
            seen_titles.add(doc.title)
            kept.append((term, doc_id))
        if payload_kind == "postings":
            pages[page_index] = kept[: codec(kept)]
            continue
        items = [payload(docs[doc_id], term, payload_kind) for term, doc_id in kept]
        _, num_stored = pack_index_page(PAGE_SIZE, items)
        pages[page_index] = kept[:num_stored]
    return pages


# --- retrieval and ranking ----------------------------------------------------------


def quantise(score: float, max_score: float) -> int:
    return round(min(score, max_score) / max_score * 255)


def retrieve(query, pages, placement, docs, payload_kind, scores=None, max_score=None, fetch=None):
    """Ranker.retrieve, with completions off (DummyCompleter) and no curation.

    For postings, the candidates are ranked by the sum of their quantised stored impacts
    over the query's terms, and only the top `fetch` are fetched from the doc store."""
    terms = tokenize(query)
    keys = set(terms) | set(get_bigrams(len(terms), terms))
    page_reads = set()
    candidates = []
    stage_one = Counter()
    for key in keys:
        for page_index in placement.lookup_pages(key):
            page_reads.add(page_index)
            for term, doc_id in pages.get(page_index, []):
                if term == key:
                    candidates.append(doc_id)
                    if payload_kind == "postings":
                        stage_one[doc_id] += quantise(scores[(term, doc_id)], max_score)
    if payload_kind == "postings":
        candidates = [doc_id for doc_id, _ in stage_one.most_common(fetch)]
    documents = []
    for doc_id in candidates:
        doc = docs[doc_id]
        # "none" stands for a two-tier fetch: the page holds no extract, and the ranker gets
        # the full one from a doc store, one read per candidate.
        # "none_nofetch" ranks on the title and URL alone, the floor if nothing is fetched.
        extract = {"short": doc.extract[:80], "none_nofetch": ""}.get(payload_kind, doc.extract)
        documents.append(Document(doc.title, doc.url, extract))
    return terms, documents, candidates, len(page_reads)


def ndcg_at_10(ranked_urls, judged):
    dcg = sum(judged.get(url, 0) / math.log2(i + 2) for i, url in enumerate(ranked_urls[:10]))
    ideal = sorted(judged.values(), reverse=True)[:10]
    idcg = sum(gain / math.log2(i + 2) for i, gain in enumerate(ideal))
    return dcg / idcg if idcg > 0 else 0.0


def evaluate(corpus, pages, placement, payload_kind, rankers, scores=None, max_score=None, fetch=None):
    docs = corpus["docs"]
    url_ids = {doc.url: doc_id for doc_id, doc in enumerate(docs)}
    on_any_page = {doc_id for kept in pages.values() for _, doc_id in kept}
    totals = defaultdict(float)
    for query in corpus["queries"]:
        judged = corpus["judgments"][query]
        terms, documents, candidate_ids, num_reads = retrieve(
            query, pages, placement, docs, payload_kind, scores, max_score, fetch
        )
        good = {url_ids[url]: gain for url, gain in judged.items() if gain >= 2 and url in url_ids}
        candidate_set = set(candidate_ids)
        totals["good_gain"] += sum(good.values())
        totals["good_gain_retrieved"] += sum(gain for doc_id, gain in good.items() if doc_id in candidate_set)
        totals["good_gain_on_a_page"] += sum(gain for doc_id, gain in good.items() if doc_id in on_any_page)
        totals["reads"] += num_reads
        totals["candidates"] += len(candidate_set)
        retrieval = Retrieval(query, terms, [], False, [], documents)
        for name, ranker in rankers.items():
            results = ranker.search_retrieved(retrieval, [])
            totals[f"ndcg_{name}"] += ndcg_at_10([result.url for result in results], judged)
    num_queries = len(corpus["queries"])
    return {
        **{key: value / num_queries for key, value in totals.items() if key.startswith("ndcg")},
        "recall_good_gain": totals["good_gain_retrieved"] / totals["good_gain"],
        "on_a_page_good_gain": totals["good_gain_on_a_page"] / totals["good_gain"],
        "reads_per_query": totals["reads"] / num_queries,
        "candidates_per_query": totals["candidates"] / num_queries,
    }


# --- posting pages: a two-stage evaluation -----------------------------------------

STAGE_ONE_FEATURES = [
    "sum_impact",
    "max_impact",
    "unigrams_matched",
    "unigram_share",
    "bigrams_matched",
    "title_unigrams",
    "url_unigrams",
    "extract_unigrams",
    "all_in_title",
    "first_position_hits",
    "best_position",
    "quality",
    "query_unigrams",
]


def stage_one_features(query, pages, placement, impacts, meta):
    """What a query can compute from the postings alone: one feature row per candidate."""
    terms = tokenize(query)
    unigrams = set(terms)
    bigrams = set(get_bigrams(len(terms), terms))
    page_reads = set()
    rows = {}
    for key in unigrams | bigrams:
        for page_index in placement.lookup_pages(key):
            page_reads.add(page_index)
            for term, doc_id in pages.get(page_index, []):
                if term != key:
                    continue
                row = rows.setdefault(doc_id, dict.fromkeys(STAGE_ONE_FEATURES, 0) | {"best_position": 4})
                impact = impacts[(term, doc_id)]
                posting = meta[(term, doc_id)]
                row["sum_impact"] += impact
                row["max_impact"] = max(row["max_impact"], impact)
                row["quality"] = posting >> 5
                if key in bigrams:
                    row["bigrams_matched"] += 1
                    continue
                position = posting >> 3 & 3
                row["unigrams_matched"] += 1
                row["title_unigrams"] += bool(posting & FIELD_BITS["title"])
                row["url_unigrams"] += bool(posting & FIELD_BITS["url"])
                row["extract_unigrams"] += bool(posting & FIELD_BITS["extract"])
                row["first_position_hits"] += position == 0
                row["best_position"] = min(row["best_position"], position)
    for row in rows.values():
        row["query_unigrams"] = len(unigrams)
        row["unigram_share"] = row["unigrams_matched"] / len(unigrams)
        row["all_in_title"] = int(row["title_unigrams"] == len(unigrams))
    doc_ids = list(rows)
    matrix = np.array([[rows[doc_id][name] for name in STAGE_ONE_FEATURES] for doc_id in doc_ids], dtype=float)
    return terms, doc_ids, matrix.reshape(len(doc_ids), len(STAGE_ONE_FEATURES)), len(page_reads)


# The features a posting of only a URL hash and an impact byte supports.
IMPACT_ONLY_FEATURES = [
    "sum_impact",
    "max_impact",
    "unigrams_matched",
    "unigram_share",
    "bigrams_matched",
    "query_unigrams",
]


def learned_stage_one(per_query, labels, features_used, folds: int = 5):
    """XGBoost ranking on the stage-one features, cross-validated by query."""
    columns = [STAGE_ONE_FEATURES.index(name) for name in features_used]
    fold_of = {query: i % folds for i, query in enumerate(random.Random(0).sample(list(per_query), len(per_query)))}
    predictions = {}
    for fold in range(folds):
        train = [query for query in per_query if fold_of[query] != fold and len(per_query[query][1])]
        features = np.vstack([per_query[query][2][:, columns] for query in train])
        targets = np.concatenate([labels[query] for query in train])
        groups = [len(per_query[query][1]) for query in train]
        model = xgboost.XGBRanker(
            objective="rank:ndcg",
            n_estimators=300,
            max_depth=4,
            learning_rate=0.05,
            lambdarank_pair_method="topk",
            lambdarank_num_pair_per_sample=50,
        )
        model.fit(features, targets, group=groups)
        for query in per_query:
            if fold_of[query] == fold and len(per_query[query][1]):
                predictions[query] = model.predict(per_query[query][2][:, columns])
    return predictions


def stage_one_order(mode, matrix, learned_scores):
    column = {name: matrix[:, i] for i, name in enumerate(STAGE_ONE_FEATURES)}
    if mode == "impact":
        score = column["sum_impact"]
    elif mode == "coord":
        # Most query words matched first, then title matches, then summed impact.
        score = column["unigrams_matched"] * 1e6 + column["title_unigrams"] * 1e3 + column["sum_impact"]
    else:
        score = learned_scores
    return np.argsort(-score, kind="stable")


def evaluate_postings(corpus, pages, placement, impacts, meta, ranker, modes, fetches):
    docs = corpus["docs"]
    url_ids = {doc.url: doc_id for doc_id, doc in enumerate(docs)}
    per_query = {query: stage_one_features(query, pages, placement, impacts, meta) for query in corpus["queries"]}
    labels = {
        query: np.array([corpus["judgments"][query].get(docs[doc_id].url, 0) for doc_id in doc_ids])
        for query, (_, doc_ids, _, _) in per_query.items()
    }
    learned = {
        "learned": learned_stage_one(per_query, labels, STAGE_ONE_FEATURES) if "learned" in modes else {},
        "learned_impact_only": (
            learned_stage_one(per_query, labels, IMPACT_ONLY_FEATURES) if "learned_impact_only" in modes else {}
        ),
    }
    num_queries = len(per_query)
    results = []
    for mode in modes:
        for fetch in fetches:
            totals = defaultdict(float)
            for query, (terms, doc_ids, matrix, num_reads) in per_query.items():
                judged = corpus["judgments"][query]
                good = {url_ids[url]: gain for url, gain in judged.items() if gain >= 2 and url in url_ids}
                order = stage_one_order(mode, matrix, learned.get(mode, {}).get(query)) if doc_ids else []
                fetched = [doc_ids[i] for i in order[:fetch]]
                totals["good_gain"] += sum(good.values())
                totals["good_gain_candidates"] += sum(good.get(doc_id, 0) for doc_id in doc_ids)
                totals["good_gain_fetched"] += sum(good.get(doc_id, 0) for doc_id in fetched)
                totals["reads"] += num_reads
                totals["candidates"] += len(doc_ids)
                documents = [Document(docs[doc_id].title, docs[doc_id].url, docs[doc_id].extract) for doc_id in fetched]
                retrieval = Retrieval(query, terms, [], False, [], documents)
                ranked = ranker.search_retrieved(retrieval, [])
                totals["ndcg_ltr"] += ndcg_at_10([result.url for result in ranked], judged)
            results.append(
                {
                    "stage_one": mode,
                    "fetch": fetch,
                    "ndcg_ltr": totals["ndcg_ltr"] / num_queries,
                    "recall_good_gain": totals["good_gain_candidates"] / totals["good_gain"],
                    "fetched_good_gain": totals["good_gain_fetched"] / totals["good_gain"],
                    "reads_per_query": totals["reads"] / num_queries,
                    "candidates_per_query": totals["candidates"] / num_queries,
                }
            )
    return results


# --- arms ---------------------------------------------------------------------------

ARMS = {
    "baseline": dict(terms="current", order="heuristic", place="hash", payload="full"),
    "tfidf10": dict(terms="tfidf10", order="heuristic", place="hash", payload="full"),
    "impact": dict(terms="tfidf10", order="impact", place="hash", payload="full"),
    "impact_noext": dict(terms="tfidf10", order="impact", place="hash", payload="none"),
    "impact_short": dict(terms="tfidf10", order="impact", place="hash", payload="short"),
    "impact_multi": dict(terms="tfidf10", order="impact", place="multi", payload="full"),
    "impact_2choice": dict(terms="tfidf10", order="impact", place="two_choice", payload="full"),
    "impact_noext_multi": dict(terms="tfidf10", order="impact", place="multi", payload="none"),
    "impact_noext_2choice": dict(terms="tfidf10", order="impact", place="two_choice", payload="none"),
    "baseline_2choice": dict(terms="current", order="heuristic", place="two_choice", payload="full"),
    "baseline_multi": dict(terms="current", order="heuristic", place="multi", payload="full"),
    "impact_noext_2choice_nofetch": dict(terms="tfidf10", order="impact", place="two_choice", payload="none_nofetch"),
    "baseline_noext": dict(terms="current", order="heuristic", place="hash", payload="none"),
    "current_impact_noext_2choice": dict(terms="current", order="impact", place="two_choice", payload="none"),
    "tfidf20_impact_noext_2choice": dict(terms="tfidf20", order="impact", place="two_choice", payload="none"),
    "qlm10_impact_noext_2choice": dict(terms="qlm10", order="impact", place="two_choice", payload="none"),
    "qlm10half_impact_noext_2choice": dict(terms="qlm10_half", order="impact", place="two_choice", payload="none"),
    "qlm10half_impact": dict(terms="qlm10_half", order="impact", place="hash", payload="full"),
    "postings_current": dict(terms="current", order="impact", place="hash", payload="postings"),
    "postings_tfidf10": dict(terms="tfidf10", order="impact", place="hash", payload="postings"),
    "postings_tfidf20": dict(terms="tfidf20", order="impact", place="hash", payload="postings"),
    "postings_qlm10half": dict(terms="qlm10_half", order="impact", place="hash", payload="postings"),
    "postings_qlm20half": dict(terms="qlm20_half", order="impact", place="hash", payload="postings"),
}


def get_scores(kind, docs, doc_terms, terms_kind, stats):
    cache_path = CACHE / f"scores-{kind}-{terms_kind}.pkl"
    if cache_path.exists():
        return pickle.loads(cache_path.read_bytes())
    pairs = [(term, doc_id) for doc_id, terms in enumerate(doc_terms) for term in terms]
    if kind == "heuristic":
        chunks = [pairs[i : i + 20000] for i in range(0, len(pairs), 20000)]
        with Pool(os.cpu_count()) as pool:
            values = [v for chunk in pool.map(heuristic_scores, [(chunk, docs) for chunk in chunks]) for v in chunk]
    else:
        values = [impact_score(term, docs[doc_id], stats) for term, doc_id in pairs]
    scores = dict(zip(pairs, values))
    cache_path.write_bytes(pickle.dumps(scores))
    return scores


def main():
    parser = ArgumentParser()
    parser.add_argument("--pages", type=int, nargs="+", default=[8192])
    parser.add_argument("--arms", default=",".join(ARMS))
    parser.add_argument("--rankers", default="heuristic,ltr")
    parser.add_argument("--docs-per-page", type=int, default=30, help="multi: copies one page is sized for")
    parser.add_argument("--max-term-pages", type=int, default=8, help="multi: most pages one term gets")
    parser.add_argument("--fetch", type=int, nargs="+", default=[10, 20, 50, 100], help="postings: docs fetched")
    parser.add_argument("--codecs", default="fixed10", help="postings: page codecs, comma separated")
    parser.add_argument("--stage-one", default="impact", help="postings: impact, coord, learned; comma separated")
    parser.add_argument("--out", default=str(CACHE / "results.jsonl"))
    args = parser.parse_args()

    settings.BLACKLIST_FILTER_AT_RETRIEVAL = False
    corpus = load_corpus()
    docs = corpus["docs"]
    stats = corpus_stats(docs)
    stats["qlm"] = query_model(corpus["queries"])
    print(f"Query model: {stats['qlm']['strings']} query strings", file=sys.stderr)
    all_rankers = {
        "heuristic": HeuristicRanker(None, DummyCompleter()),
        "ltr": MMRRanker(
            LTRRanker(None, DummyCompleter(), RustXGBPipeline.from_model_path(str(settings.RUST_MODEL_PATH)), False)
        ),
    }
    rankers = {name: all_rankers[name] for name in args.rankers.split(",")}

    doc_terms_cache = {}
    for arm_name in args.arms.split(","):
        arm = ARMS[arm_name]
        if arm["terms"] not in doc_terms_cache:
            selector = TERM_SELECTORS[arm["terms"]]
            doc_terms_cache[arm["terms"]] = [selector(doc, stats) for doc in docs]
        doc_terms = doc_terms_cache[arm["terms"]]
        scores = get_scores(arm["order"], docs, doc_terms, arm["terms"], stats)
        term_counts = Counter(term for terms in doc_terms for term in terms)
        if arm["payload"] == "postings":
            run_postings(arm_name, arm, args, corpus, doc_terms, scores, term_counts, all_rankers["ltr"])
            continue
        for num_pages in args.pages:
            start = time.time()
            placement = Placement(arm["place"], num_pages, term_counts, args.docs_per_page, args.max_term_pages)
            pages = build(docs, doc_terms, scores, placement, arm["payload"])
            copies = sum(len(kept) for kept in pages.values())
            docs_kept = len({doc_id for kept in pages.values() for _, doc_id in kept})
            fetches = args.fetch if arm["payload"] == "postings" else [None]
            max_score = max(scores.values())
            for fetch in fetches:
                result = {
                    "arm": arm_name,
                    **arm,
                    "pages": num_pages,
                    "mb": num_pages * PAGE_SIZE / 2**20,
                    "fetch": fetch,
                    "terms_per_doc": sum(map(len, doc_terms)) / len(docs),
                    "copies_per_doc": copies / len(docs),
                    "docs_kept": docs_kept,
                    "multi_page_terms": len(placement.term_pages),
                    **evaluate(corpus, pages, placement, arm["payload"], rankers, scores, max_score, fetch),
                    "seconds": round(time.time() - start),
                }
                print(json.dumps(result), flush=True)
                with open(args.out, "a") as out:
                    out.write(json.dumps(result) + "\n")


def run_postings(arm_name, arm, args, corpus, doc_terms, scores, term_counts, ranker):
    docs = corpus["docs"]
    meta = get_meta(docs, doc_terms, arm["terms"])
    max_score = max(scores.values())
    impacts = {pair: quantise(score, max_score) for pair, score in scores.items()}
    url_hashes = [mmh3.hash64(doc.url, signed=False)[0] for doc in docs]
    for codec_name in args.codecs.split(","):
        codec = CODECS[codec_name]

        def fit(kept):
            return codec(kept, url_hashes=url_hashes, meta=meta, impacts=impacts)

        for num_pages in args.pages:
            start = time.time()
            placement = Placement(arm["place"], num_pages, term_counts, args.docs_per_page, args.max_term_pages)
            pages = build(docs, doc_terms, scores, placement, "postings", codec=fit)
            copies = sum(len(kept) for kept in pages.values())
            groups = sum(len({term for term, _ in kept}) for kept in pages.values())
            build_info = {
                "arm": arm_name,
                **arm,
                "codec": codec_name,
                "pages": num_pages,
                "mb": num_pages * PAGE_SIZE / 2**20,
                "terms_per_doc": sum(map(len, doc_terms)) / len(docs),
                "copies_per_doc": copies / len(docs),
                "postings_per_page": copies / num_pages,
                "terms_per_page": groups / num_pages,
                "docs_kept": len({doc_id for kept in pages.values() for _, doc_id in kept}),
            }
            modes = args.stage_one.split(",")
            for result in evaluate_postings(corpus, pages, placement, impacts, meta, ranker, modes, args.fetch):
                row = build_info | result | {"seconds": round(time.time() - start)}
                print(json.dumps(row), flush=True)
                with open(args.out, "a") as out:
                    out.write(json.dumps(row) + "\n")


if __name__ == "__main__":
    main()
