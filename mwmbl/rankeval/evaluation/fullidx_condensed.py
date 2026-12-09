"""Condensed NDCG@10: rank as production does, then score only the judged results."""

import sys
from pathlib import Path

import numpy as np

from mwmbl.rankeval.evaluation.tantivy_eval import (
    bootstrap_interval,
    load_candidates,
    load_judgments,
    ndcg_at_10,
    normalise_url,
    production_ranker,
    rank,
    zero_scores,
)

judgments = load_judgments()
ranker = production_ranker()
scores = {}
for arm in sys.argv[1:]:
    candidates = load_candidates(Path(arm) / "candidates.jsonl")
    zero = zero_scores(candidates, False)
    per_query = {}
    for query, graded in judgments.items():
        urls = [p.url for p in rank(ranker, query, candidates.get(query), zero)]
        judged = [u for u in urls if normalise_url(u) in graded]
        per_query[query] = ndcg_at_10(judged, graded)[0]
    scores[arm] = per_query
base = scores[sys.argv[1]]
for arm, per_query in scores.items():
    diff = np.array([per_query[q] - base[q] for q in base])
    low, high = bootstrap_interval(diff)
    print(
        f"{Path(arm).name:15s} condensed NDCG@10 {np.mean(list(per_query.values())):.3f}  {diff.mean():+.3f} [{low:+.3f}, {high:+.3f}]"
    )
