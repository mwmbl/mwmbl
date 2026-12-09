"""Train a model that tells terms people search for from the junk an IDF arm files under.

Picking a document's terms by IDF favours whatever is rarest, and much of that is junk: a
bigram of a word and a "|", a tweet ID, a hex colour, a hyphenated URL slug. The model is
a logistic regression over the shape of a term (each token's kind and length, and a
bigram's pair of kinds), not its words, so it carries over to rare terms it never saw.
Positives are the unigrams and bigrams of the scraped autocomplete data (`fullidx_eval.py
query-model`, which holds the evaluation queries out); negatives are the terms the IDF arm
picks for a sample of the index (`fullidx_eval sample-terms`). `fullidx_eval term-features`
computes the features, so the build's `model:N:THRESHOLD` arm scores terms exactly as
they were trained.

    uv run python -m mwmbl.rankeval.evaluation.fullidx_term_model \\
        sample.jsonl query-terms.tsv term-model.json --queries queries.jsonl

The model the evaluation used is `fullidx_term_model.json`, next to this file: trained on
`sample-terms --pages 2000` of the 2026-12-01 index with the 2026-12-08 IDF table. Build
with it as `fullidx_eval build ... --arm model:10:0.2 --term-model
mwmbl/rankeval/evaluation/fullidx_term_model.json`.
"""

import html
import json
import random
import subprocess
from argparse import ArgumentParser
from pathlib import Path

import numpy as np
from sklearn.feature_extraction import DictVectorizer
from sklearn.linear_model import LogisticRegression

from mwmbl.indexer.index import STOPWORDS
from mwmbl.rankeval.evaluation.old_index_pages import read_queries
from mwmbl.tokenizer import get_bigrams, tokenize

BINARY = Path("rust/index_server/target/release/fullidx_eval")
THRESHOLDS = (0.1, 0.2, 0.3, 0.4, 0.5)


def term_features(terms: list[str]) -> list[dict[str, int]]:
    text = "".join(f"{term}\n" for term in terms)
    output = subprocess.run([BINARY, "term-features"], input=text, capture_output=True, text=True, check=True)
    lines = output.stdout.split("\n")[:-1]
    assert len(lines) == len(terms)
    return [dict.fromkeys(line.split("\t"), 1) for line in lines]


def query_terms(path: Path) -> list[str]:
    # The autocomplete data escapes apostrophes as &#39;
    lines = path.read_text().splitlines()
    return sorted({html.unescape(line.rsplit("\t", 1)[0]) for line in lines})


def chosen_terms(path: Path) -> list[str]:
    terms = [term for line in path.read_text().split("\n")[:-1] for term, _, _ in json.loads(line)["terms"]]
    random.Random(0).shuffle(terms)
    return terms


def eval_query_terms(path: Path) -> list[str]:
    terms = set()
    for query in read_queries(path):
        tokens = tokenize(query)
        terms |= set(tokens) | set(get_bigrams(len(tokens), tokens))
    return sorted(terms - STOPWORDS)


def run():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("sample", type=Path, help="what `fullidx_eval sample-terms` wrote")
    parser.add_argument("query_terms", type=Path, help="what `fullidx_eval.py query-model` wrote")
    parser.add_argument("output", type=Path)
    parser.add_argument("--queries", type=Path, required=True, help="the evaluation queries, to report on")
    args = parser.parse_args()

    positives = query_terms(args.query_terms)
    negatives = chosen_terms(args.sample)
    vectorizer = DictVectorizer()
    features = vectorizer.fit_transform(term_features(positives + negatives))
    labels = np.array([1] * len(positives) + [0] * len(negatives))
    model = LogisticRegression(class_weight="balanced", max_iter=2000).fit(features, labels)
    weights = dict(zip(vectorizer.get_feature_names_out(), model.coef_[0].tolist(), strict=True))
    args.output.write_text(json.dumps({"bias": float(model.intercept_[0]), "weights": weights}, indent=1))

    held_out = eval_query_terms(args.queries)
    held_out_probabilities = model.predict_proba(vectorizer.transform(term_features(held_out)))[:, 1]
    chosen_probabilities = model.predict_proba(features[len(positives) :])[:, 1]
    print(f"{len(positives)} query terms, {len(negatives)} chosen terms")
    for threshold in THRESHOLDS:
        kept = np.mean(held_out_probabilities >= threshold)
        dropped = np.mean(chosen_probabilities < threshold)
        print(f"Threshold {threshold}: keeps {kept:.1%} of evaluation query terms, drops {dropped:.1%} of chosen terms")
    lowest = [held_out[i] for i in np.argsort(held_out_probabilities)[:20]]
    print(f"Evaluation query terms it likes least: {lowest}")


if __name__ == "__main__":
    run()
