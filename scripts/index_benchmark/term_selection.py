"""NDCG@10 vs index size when each doc is filed under a different choice of terms.

usage: uv run --with tantivy python scripts/index_benchmark/term_selection.py OUT VARIANT[,VARIANT...] PAGES[,PAGES...]
variants: current, titleurl, idf10, idf15, d2q, d2q_only, d2q_idf10, d2q_select10
The d2q variants read OUT/d2q.jsonl from doc2query_generate.py. Results append to OUT/variants.jsonl.
"""

import json
import math
import os
import sys
from collections import Counter
from urllib.parse import unquote

OUT_DIR, VARIANTS, PAGES = sys.argv[1], sys.argv[2].split(","), [int(p) for p in sys.argv[3].split(",")]
import index_efficiency as ie  # noqa: E402

import mwmbl.indexer.index_batches as index_batches  # noqa: E402
from mwmbl.indexer.index import STOPWORDS, get_index_tokens, prepare_url_for_tokenizing, tokenize_document  # noqa: E402
from mwmbl.tinysearchengine.indexer import Document, TinyIndex, TokenizedDocument  # noqa: E402
from mwmbl.tinysearchengine.rank import HeuristicRanker  # noqa: E402
from mwmbl.tokenizer import get_bigrams, tokenize  # noqa: E402

FIELD_WEIGHTS = {"title": 3.0, "url": 2.0, "extract": 1.0}

docs, judgments = ie.load()


def field_terms(url, title, extract):
    url_tokens = tokenize(prepare_url_for_tokenizing(unquote(url)))
    return {
        "title": get_index_tokens(tokenize(title)),
        "url": get_index_tokens(url_tokens),
        "extract": get_index_tokens(tokenize(extract)),
    }


def content_terms(tokens):
    """Unigrams and bigrams of a generated query, without stopword-only noise like 'who is'."""
    unigrams = [t for t in tokens if t not in STOPWORDS]
    bigrams = [b for b in get_bigrams(len(tokens), tokens) if not any(w in STOPWORDS for w in b.split())]
    return set(unigrams) | set(bigrams)


document_frequency = Counter()
for d in docs:
    document_frequency.update(set().union(*field_terms(d.url, d.title, d.extract).values()))
NUM_DOCS = len(docs)

d2q = {}
if any(v.startswith("d2q") for v in VARIANTS):
    for line in open(f"{OUT_DIR}/d2q.jsonl"):
        r = json.loads(line)
        d2q[r["url"]] = set().union(*(content_terms(tokenize(q)) for q in r["queries"]))


def idf_top(k):
    def select(url, title, extract):
        weight = Counter()
        for field, terms in field_terms(url, title, extract).items():
            for term in terms:
                weight[term] = max(weight[term], FIELD_WEIGHTS[field])
        scored = {t: w * math.log(NUM_DOCS / document_frequency[t]) for t, w in weight.items()}
        return set(sorted(scored, key=scored.get, reverse=True)[:k])

    return select


def d2q_idf_top(k):
    """Top k of the doc's own terms and its generated-query terms, by IDF x weight. A term the
    generated queries use counts as much as a title term: it is what the doc is likely searched by."""

    def select(url, title, extract):
        weight = Counter()
        for field, terms in field_terms(url, title, extract).items():
            for term in terms:
                weight[term] = max(weight[term], FIELD_WEIGHTS[field])
        for term in d2q.get(url, set()):
            weight[term] = max(weight[term], FIELD_WEIGHTS["title"])
        scored = {t: w * math.log(NUM_DOCS / max(document_frequency[t], 1)) for t, w in weight.items()}
        return set(sorted(scored, key=scored.get, reverse=True)[:k])

    return select


def d2q_select_top(k):
    """Top k of the doc's own terms only: the ones its generated queries use first, then by IDF x weight.
    doc2query picks terms here; it adds none the doc does not contain."""

    def select(url, title, extract):
        weight = Counter()
        for field, terms in field_terms(url, title, extract).items():
            for term in terms:
                weight[term] = max(weight[term], FIELD_WEIGHTS[field])
        generated = d2q.get(url, set())
        scored = {t: (t in generated, w * math.log(NUM_DOCS / document_frequency[t])) for t, w in weight.items()}
        return set(sorted(scored, key=scored.get, reverse=True)[:k])

    return select


SELECTORS = {
    "d2q_select10": d2q_select_top(10),
    "d2q_idf10": d2q_idf_top(10),
    "current": lambda url, title, extract: None,
    "titleurl": lambda url, title, extract: (lambda f: f["title"] | f["url"])(field_terms(url, title, extract)),
    "idf10": idf_top(10),
    "idf15": idf_top(15),
    "d2q": lambda url, title, extract: (
        (lambda f: f["title"] | f["url"])(field_terms(url, title, extract)) | d2q.get(url, set())
    ),
    "d2q_only": lambda url, title, extract: d2q.get(url, set()),
}


def run(variant, num_pages):
    select = SELECTORS[variant]
    terms_per_doc = []

    def tokenize_variant(url, title, extract, score):
        chosen = select(url, title, extract)
        if chosen is None:
            document = tokenize_document(url, title, extract, score)
        else:
            document = TokenizedDocument(tokens=list(chosen), url=url, title=title, extract=extract, score=score)
        terms_per_doc.append(len(document.tokens))
        return document

    index_batches.tokenize_document = tokenize_variant
    path = f"{OUT_DIR}/variant-{variant}-{num_pages}.tinysearch"
    if os.path.exists(path):
        os.remove(path)
    TinyIndex.create(Document, path, num_pages=num_pages, page_size=4096)
    index_batches.index_pages(path, index_batches.preprocess_documents(docs, path))
    with TinyIndex(Document, path) as idx:
        stored = {d.url for i in range(num_pages) for d in idx.get_page(i)}
        ranker = HeuristicRanker(idx, None)
        scores = [
            ie.ndcg(ie.dedupe(d.url for d in ranker.search(q + " ", [], False)), rels) for q, rels in judgments.items()
        ]
    os.remove(path)
    row = dict(
        variant=variant,
        pages=num_pages,
        mb=num_pages * 4096 / 2**20,
        terms_per_doc=sum(terms_per_doc) / len(terms_per_doc),
        docs=len(stored),
        ndcg=ie.mean(scores),
    )
    print("RESULT", json.dumps(row), flush=True)
    with open(f"{OUT_DIR}/variants.jsonl", "a") as f:
        f.write(json.dumps(row) + "\n")


for variant in VARIANTS:
    for num_pages in PAGES:
        run(variant, num_pages)
