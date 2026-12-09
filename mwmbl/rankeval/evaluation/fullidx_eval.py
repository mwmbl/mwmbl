"""Evaluate how documents are filed, on the full index, without reindexing it.

The evaluation queries read a few thousand of the index's pages. `fullidx_eval scan`
(rust/index_server/src/bin/fullidx_eval.rs) reads the whole index once and keeps the
documents that could be filed on those pages; `fullidx_eval build` files them under one
arm's terms and writes the pages as a full reindex would leave them. This runs production's
retrieval and ranking over each arm's pages and scores them.

    keys QUERIES OUT              the pages the queries read, and each query's, as pages.json
    candidates ARM_DIR...         ARM_DIR/candidates.jsonl: production's retrieval for each query
    report BASELINE ARM_DIR...    recall, pass-3 NDCG@10, and how many queries read an
                                  unverified page, against the baseline arm
    query-model AUTOCOMPLETE OUT  each term's count in the scraped autocomplete queries and
                                  suggestions, as `term<TAB>count` lines, for the arms that
                                  favour terms people search for

An arm directory is what `fullidx_eval build` writes, or `old_index_pages extract` for the
live index. A page is unverified if the scan may have cut its offers short: too few of the
arm's offers to one of its head terms reached the scan's threshold for that term.

    uv run python -m mwmbl.rankeval.evaluation.fullidx_eval keys queries.jsonl pages.json
    uv run python -m mwmbl.rankeval.evaluation.fullidx_eval candidates builds/*
    uv run python -m mwmbl.rankeval.evaluation.fullidx_eval report builds/today builds/first10
"""

import csv
import json
from argparse import ArgumentParser
from collections import Counter
from pathlib import Path

import numpy as np

from mwmbl.rankeval.evaluation.old_index_pages import (
    MANIFEST_FILE,
    ExtractedPages,
    candidates,
    read_queries,
    retrieval_keys,
)
from mwmbl.rankeval.evaluation.tantivy_eval import (
    bootstrap_interval,
    load_candidates,
    load_judgments,
    ndcg_scores,
    production_ranker,
    recall_scores,
)
from mwmbl.tinysearchengine.completer import Completer
from mwmbl.tinysearchengine.indexer import key_page_index
from mwmbl.tokenizer import get_bigrams, tokenize

CANDIDATES_FILE = "candidates.jsonl"
NUM_PAGES = 102_400_000
RECALL_DEPTHS = (10, 100)


def run_keys(args) -> None:
    completer = Completer()
    queries = read_queries(args.queries)
    query_pages = {
        query: sorted({key_page_index(key, NUM_PAGES) for key in retrieval_keys([query], completer)})
        for query in queries
    }
    pages = sorted({page for pages in query_pages.values() for page in pages})
    args.output.write_text(json.dumps({"pages": pages, "query_pages": query_pages}))
    print(f"{len(queries)} queries read {len(pages)} pages")


def run_candidates(args) -> None:
    queries = read_queries(args.queries)
    completer = Completer()
    for arm_dir in args.arm_dirs:
        with ExtractedPages(arm_dir) as tiny_index, open(arm_dir / CANDIDATES_FILE, "w") as output:
            for line in candidates(tiny_index, completer, queries):
                output.write(json.dumps(line) + "\n")
        print(f"Wrote {arm_dir / CANDIDATES_FILE}")


def unverified_share(arm_dir: Path, query_pages: dict[str, list[int]], queries: list[str]) -> float:
    unverified = {int(page) for page in json.loads((arm_dir / MANIFEST_FILE).read_text()).get("unverified", {})}
    return float(np.mean([bool(unverified & set(query_pages[query])) for query in queries]))


def run_report(args) -> None:
    judgments = load_judgments()
    ranker = production_ranker()
    query_pages = json.loads(args.pages.read_text())["query_pages"]
    arm_dirs = [args.baseline, *args.arms]
    arms = {arm_dir: load_candidates(arm_dir / CANDIDATES_FILE) for arm_dir in arm_dirs}
    baseline = ndcg_scores(arms[args.baseline], judgments, ranker, bm25_score=False)
    queries = sorted(baseline)
    baseline_ndcg = np.array([baseline[query][0] for query in queries])
    print(f"{len(queries)} queries. Unjudged results count as 0, so NDCG is a lower bound.\n")
    recall_header = " | ".join(f"R@{depth}" for depth in RECALL_DEPTHS)
    print(f"| Arm | {recall_header} | Candidates | NDCG@10 | Judged in top 10 | vs baseline, 95% CI | Unverified |")
    print("|---|" + "---|" * (len(RECALL_DEPTHS) + 5))
    for arm_dir, arm in arms.items():
        is_baseline = arm_dir == args.baseline
        recalls = [np.mean(list(recall_scores(arm, judgments, depth).values())) for depth in RECALL_DEPTHS]
        num_candidates = np.mean([len(arm.get(query)) for query in queries])
        scores = baseline if is_baseline else ndcg_scores(arm, judgments, ranker, bm25_score=False)
        arm_ndcg = np.array([scores[query][0] for query in queries])
        judged = np.mean([scores[query][1] for query in queries])
        difference = arm_ndcg - baseline_ndcg
        low, high = bootstrap_interval(difference)
        comparison = "" if is_baseline else f"{difference.mean():+.3f} [{low:+.3f}, {high:+.3f}]"
        unverified = unverified_share(arm_dir, query_pages, queries)
        recall_cells = " | ".join(f"{value:.3f}" for value in recalls)
        print(
            f"| {arm_dir.name} | {recall_cells} | {num_candidates:.0f} | {arm_ndcg.mean():.3f} | {judged:.2f} "
            f"| {comparison} | {unverified:.0%} |"
        )


def query_term_counts(autocomplete: Path, eval_queries: list[str]) -> Counter:
    """How many distinct queries and suggestions hold each unigram and bigram.

    A row is dropped if its seed is an evaluation query or its suggestion contains one, so
    the model never sees the queries it is scored on.
    """
    held_out = {" ".join(tokenize(query)) for query in eval_queries}
    strings = set()
    with open(autocomplete) as rows:
        for row in csv.DictReader(rows):
            seed = " ".join(tokenize(row["query"]))
            suggestion = " ".join(tokenize(row["suggestion"]))
            padded = f" {suggestion} "
            if seed in held_out or any(f" {query} " in padded for query in held_out):
                continue
            strings |= {seed, suggestion}
    counts = Counter()
    for string in strings:
        tokens = string.split()
        counts.update(set(tokens) | set(get_bigrams(len(tokens), tokens)))
    return counts


def run_query_model(args):
    eval_queries = read_queries(args.queries)
    counts = query_term_counts(args.autocomplete, eval_queries)
    with open(args.output, "w") as output:
        for term, count in counts.most_common():
            output.write(f"{term}\t{count}\n")
    print(f"Wrote {len(counts)} terms to {args.output}")


def run():
    parser = ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    keys_parser = commands.add_parser("keys", help="the pages the queries read")
    keys_parser.add_argument("queries", type=Path)
    keys_parser.add_argument("output", type=Path)
    candidates_parser = commands.add_parser("candidates", help="production's retrieval over each arm's pages")
    candidates_parser.add_argument("arm_dirs", type=Path, nargs="+")
    candidates_parser.add_argument("--queries", type=Path, required=True)
    report_parser = commands.add_parser("report", help="score the arms against the baseline")
    report_parser.add_argument("baseline", type=Path)
    report_parser.add_argument("arms", type=Path, nargs="*")
    report_parser.add_argument("--pages", type=Path, required=True, help="what keys wrote")
    model_parser = commands.add_parser("query-model", help="term counts in the autocomplete data")
    model_parser.add_argument("autocomplete", type=Path)
    model_parser.add_argument("output", type=Path)
    model_parser.add_argument("--queries", type=Path, required=True, help="the evaluation queries, held out")
    args = parser.parse_args()
    commands_by_name = {
        "keys": run_keys,
        "candidates": run_candidates,
        "report": run_report,
        "query-model": run_query_model,
    }
    commands_by_name[args.command](args)


if __name__ == "__main__":
    run()
