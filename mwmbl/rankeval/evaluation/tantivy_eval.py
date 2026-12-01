"""Should search retrieve from tantivy instead of the TinyIndex? Cutover step 3 of #717.

Each arm is a candidates file: JSON lines of {"query", "results"}, the results being what
retrieval passes to the ranker. Production's come from `old_index_pages candidates`;
tantivy's from `grid`, which runs `index-tool retrieve` once per retrieval config.

    queries OUT                    the pass-3 queries, as {"query", "terms"} lines
    grid INDEX OUT_DIR             tantivy candidates for each combination of weights
    recall ARM...                  recall@K of the pass-3 relevant URLs, before ranking
    ndcg BASELINE ARM...           pass-3 NDCG@10 after production's LTR + MMR ranking
    tune ARM...                    choose a config by cross-validation over query folds
    lists ARM OUT                  the ranked top tens, for holistic_judge.py

A URL is relevant to recall if pass 3 gave it an overall grade of at least 4. NDCG's gains
are the overall grades, and its ideal is the best ten graded URLs for the query, whichever
arm found them. Pass 3 judged the pool production and other engines returned, so a page
only tantivy finds is more often unjudged, and unjudged pages count as 0: tantivy's NDCG is
a lower bound, and `ndcg` reports the share of each arm's top ten that was judged.

Ranking is production's own code: MMRRanker(LTRRanker) with the deployed model, over a
Retrieval built from the candidates. Wikipedia and the blacklist are left out of both arms.
The model takes each candidate's index score as a feature, trained on the TinyIndex's,
which are 0 for most pages; tantivy's results are given 0 too, unless --bm25-score.

    uv run python -m mwmbl.rankeval.evaluation.tantivy_eval queries queries.jsonl
    uv run python -m mwmbl.rankeval.evaluation.tantivy_eval grid idx/ grid/ --limit 200 \\
        --title-boost 1 2 4 --url-boost 0.5 1 --phrase-boost 0 1
    uv run python -m mwmbl.rankeval.evaluation.tantivy_eval recall production.jsonl grid/*.jsonl
"""

import itertools
import json
import os
import subprocess
import sys
from argparse import ArgumentParser
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import django
import numpy as np

# The blacklist is read from Redis, which an offline evaluation has no reason to need.
os.environ.setdefault("BLACKLIST_FILTER_AT_RETRIEVAL", "false")
# Nothing here needs the database or Redis, and the test settings start Django without either.
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "mwmbl.settings_test")
django.setup()

from django.conf import settings  # noqa: E402

from mwmbl.rankeval.evaluation.haiku_arms_report import ndcg, normalise_url  # noqa: E402
from mwmbl.rankeval.paths import ROOT_DIR  # noqa: E402
from mwmbl.tinysearchengine.completer import Completer  # noqa: E402
from mwmbl.tinysearchengine.indexer import Document  # noqa: E402
from mwmbl.tinysearchengine.ltr import RustXGBPipeline  # noqa: E402
from mwmbl.tinysearchengine.ltr_rank import LTRRanker  # noqa: E402
from mwmbl.tinysearchengine.mmr_rank import MMRRanker  # noqa: E402
from mwmbl.tinysearchengine.rank import Retrieval  # noqa: E402
from mwmbl.tokenizer import tokenize  # noqa: E402

JUDGMENTS_PATH = ROOT_DIR / "devdata" / "llm_relabel" / "pass3_judgments.jsonl"
INDEX_TOOL = ROOT_DIR / "rust" / "mwmbl_index" / "target" / "release" / "index-tool"
RELEVANT_OVERALL = 4
NUM_RESULTS = 10
RECALL_DEPTHS = (10, 50, 100, 200, 500, 1000)
BOOTSTRAP_SAMPLES = 2000

Judgments = dict[str, dict[str, int]]


@dataclass
class Candidates:
    """An arm's candidates for each query. Production's are marked as the TinyIndex's, whose
    scores the ranking model was trained on; tantivy's BM25 scores are on another scale."""

    by_query: dict[str, list[dict]]
    from_tinyindex: bool

    def get(self, query: str) -> list[dict]:
        return self.by_query.get(query, [])


def load_judgments(path: Path = JUDGMENTS_PATH) -> Judgments:
    """Each query's pass-3 overall grades, by normalised URL, the best where URLs collide."""
    judgments: Judgments = {}
    for line in path.read_text().splitlines():
        record = json.loads(line)
        graded = judgments.setdefault(record["query"], {})
        key = normalise_url(record["url"])
        graded[key] = max(graded.get(key, 0), record["overall"])
    return judgments


def load_candidates(path: Path) -> Candidates:
    # Not splitlines, which also splits on the U+2028s and the like that extracts hold.
    with open(path) as file:
        lines = [json.loads(line) for line in file]
    from_tinyindex = any(line.get("retriever") == "tinyindex" for line in lines)
    return Candidates({line["query"]: line["results"] for line in lines}, from_tinyindex)


def query_terms(query: str, completer: Completer | None) -> list[str]:
    """The query's terms, and with a completer the completions of its last, as production adds them."""
    terms = tokenize(query)
    if completer is None or not terms:
        return terms
    return terms + completer.complete(terms[-1])


def recall(urls: list[str], graded: dict[str, int], depth: int) -> float | None:
    """The share of the relevant URLs in the top depth, or None if none is relevant."""
    relevant = {url for url, overall in graded.items() if overall >= RELEVANT_OVERALL}
    if not relevant:
        return None
    found = {normalise_url(url) for url in urls[:depth]}
    return len(relevant & found) / len(relevant)


def ndcg_at_10(urls: list[str], graded: dict[str, int]) -> tuple[float, float]:
    """Pass-3 NDCG@10 of a ranking, with unjudged pages as 0, and the share of it judged."""
    seen: set[str] = set()
    gains = []
    judged = 0
    for url in urls[:NUM_RESULTS]:
        key = normalise_url(url)
        if key in graded:
            judged += 1
        gains.append(0 if key in seen else graded.get(key, 0))
        seen.add(key)
    judged_share = judged / len(gains) if gains else 0.0
    return ndcg(gains, list(graded.values())), judged_share


def production_ranker() -> MMRRanker:
    """search_setup's ranker without Wikipedia. Ranking a Retrieval reads neither index nor completer."""
    model = RustXGBPipeline.from_model_path(str(settings.RUST_MODEL_PATH))
    return MMRRanker(LTRRanker(None, None, model, include_wiki=False))


def to_document(result: dict, zero_score: bool) -> Document:
    """A candidate as a Document. Tantivy's results have no state: tantivy holds no curations."""
    return Document(
        title=result["title"],
        url=result["url"],
        extract=result["extract"],
        score=0.0 if zero_score else result["score"],
        state=result.get("state"),
        source=result["source"],
    )


def rank(ranker: MMRRanker, query: str, results: list[dict], zero_score: bool) -> list[Document]:
    """Production's ranking of the candidates, as search_retrieved would rank its own retrieval."""
    pages = [to_document(result, zero_score) for result in results]
    retrieval = Retrieval(query, tokenize(query), [], query.endswith(" "), [], pages)
    return ranker.search_retrieved(retrieval, [])


def bootstrap_interval(values: np.ndarray, seed: int = 0) -> tuple[float, float]:
    rng = np.random.default_rng(seed)
    means = [values[rng.integers(0, len(values), len(values))].mean() for _ in range(BOOTSTRAP_SAMPLES)]
    return float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5))


def recall_scores(candidates: Candidates, judgments: Judgments, depth: int) -> dict[str, float]:
    scores = {}
    for query, graded in judgments.items():
        urls = [result["url"] for result in candidates.get(query)]
        value = recall(urls, graded, depth)
        if value is not None:
            scores[query] = value
    return scores


def zero_scores(candidates: Candidates, bm25_score: bool) -> bool:
    """Whether to give the ranker 0 for each candidate's score: for tantivy's, unless asked for BM25.

    The model's item_score feature was trained on the TinyIndex's scores, which are 0 (None)
    for most pages and a few hundredths for the rest; BM25 runs to tens.
    """
    return not candidates.from_tinyindex and not bm25_score


def ndcg_scores(
    candidates: Candidates, judgments: Judgments, ranker: MMRRanker, bm25_score: bool
) -> dict[str, tuple[float, float]]:
    """Each judged query's NDCG@10 and judged share after ranking."""
    zero_score = zero_scores(candidates, bm25_score)
    scores = {}
    for query, graded in judgments.items():
        ranked = rank(ranker, query, candidates.get(query), zero_score)
        scores[query] = ndcg_at_10([page.url for page in ranked], graded)
    return scores


def cross_validate(
    scores: dict[str, dict[str, float]], num_folds: int, seed: int = 0
) -> tuple[dict[str, float], list[str]]:
    """Each query's score under the config chosen on the other folds, and the config each fold chose.

    scores maps each config to its per-query scores; a query missing from a config scores 0.
    """
    queries = sorted(set().union(*(per_query.keys() for per_query in scores.values())))
    order = np.random.default_rng(seed).permutation(len(queries))
    folds = [[queries[i] for i in order[fold::num_folds]] for fold in range(num_folds)]
    held_out: dict[str, float] = {}
    chosen = []
    for fold in folds:
        test = set(fold)
        train = [query for query in queries if query not in test]
        best = max(scores, key=lambda config: np.mean([scores[config].get(query, 0.0) for query in train]))
        chosen.append(best)
        held_out.update({query: scores[best].get(query, 0.0) for query in fold})
    return held_out, chosen


def config_name(limit: int, title: float, url: float, extract: float, phrase: float) -> str:
    return f"k{limit}-t{title:g}-u{url:g}-e{extract:g}-p{phrase:g}"


def run_grid(args) -> None:
    args.output_dir.mkdir(parents=True, exist_ok=True)
    grid = itertools.product(args.title_boost, args.url_boost, args.extract_boost, args.phrase_boost)
    for title, url, extract, phrase in grid:
        output = args.output_dir / f"{config_name(args.limit, title, url, extract, phrase)}.jsonl"
        command = [
            str(args.index_tool),
            "retrieve",
            str(args.index),
            str(args.queries),
            f"--limit={args.limit}",
            f"--title-boost={title}",
            f"--url-boost={url}",
            f"--extract-boost={extract}",
            f"--phrase-boost={phrase}",
            f"--threads={args.threads}",
            "--output=urls" if args.urls_only else "--output=documents",
        ]
        with open(output, "w") as out:
            subprocess.run(command, stdout=out, check=True)
        print(output, file=sys.stderr)


def run_recall(args) -> None:
    judgments = load_judgments()
    print("| Arm | " + " | ".join(f"R@{depth}" for depth in args.depths) + " | Mean results |")
    print("|---|" + "---|" * (len(args.depths) + 1))
    for path in args.arms:
        candidates = load_candidates(path)
        cells = [np.mean(list(recall_scores(candidates, judgments, depth).values())) for depth in args.depths]
        mean_results = np.mean([len(candidates.get(query)) for query in judgments])
        print(f"| {path.stem} | " + " | ".join(f"{cell:.3f}" for cell in cells) + f" | {mean_results:.0f} |")


def run_ndcg(args) -> None:
    judgments = load_judgments()
    ranker = production_ranker()
    baseline = ndcg_scores(load_candidates(args.baseline), judgments, ranker, args.bm25_score)
    queries = sorted(baseline)
    baseline_ndcg = np.array([baseline[query][0] for query in queries])
    print(f"{len(queries)} queries. Unjudged results count as 0, so NDCG is a lower bound.\n")
    print("| Arm | NDCG@10 | Judged share of top 10 | vs baseline, 95% CI |")
    print("|---|---|---|---|")
    for path in [args.baseline, *args.arms]:
        is_baseline = path == args.baseline
        scores = baseline if is_baseline else ndcg_scores(load_candidates(path), judgments, ranker, args.bm25_score)
        arm_ndcg = np.array([scores[query][0] for query in queries])
        judged = np.mean([scores[query][1] for query in queries])
        difference = arm_ndcg - baseline_ndcg
        low, high = bootstrap_interval(difference)
        comparison = "" if is_baseline else f"{difference.mean():+.3f} [{low:+.3f}, {high:+.3f}]"
        print(f"| {path.stem} | {arm_ndcg.mean():.3f} | {judged:.2f} | {comparison} |")


def run_tune(args) -> None:
    judgments = load_judgments()
    score: Callable[[Candidates], dict[str, float]]
    if args.metric == "ndcg":
        ranker = production_ranker()

        def score(candidates: Candidates) -> dict[str, float]:
            scores = ndcg_scores(candidates, judgments, ranker, args.bm25_score)
            return {query: value for query, (value, _) in scores.items()}
    else:

        def score(candidates: Candidates) -> dict[str, float]:
            return recall_scores(candidates, judgments, args.depth)

    scores = {path.stem: score(load_candidates(path)) for path in args.arms}
    held_out, chosen = cross_validate(scores, args.folds)
    in_sample = {config: np.mean(list(per_query.values())) for config, per_query in scores.items()}
    best = max(in_sample, key=in_sample.__getitem__)
    held_out_values = np.array(list(held_out.values()))
    low, high = bootstrap_interval(held_out_values)
    metric = "NDCG@10" if args.metric == "ndcg" else f"recall@{args.depth}"
    print(f"{metric} over {len(held_out)} queries, {args.folds} folds\n")
    for config, value in sorted(in_sample.items(), key=lambda item: -item[1]):
        print(f"  {value:.4f}  {config}")
    print(f"\nBest on all queries: {best} ({in_sample[best]:.4f}, optimistic)")
    print(f"Cross-validated: {held_out_values.mean():.4f} [{low:.4f}, {high:.4f}]")
    print(f"Chosen per fold: {', '.join(chosen)}")


def run_lists(args) -> None:
    judgments = load_judgments()
    ranker = production_ranker()
    candidates = load_candidates(args.arm)
    zero_score = zero_scores(candidates, args.bm25_score)
    lists = {}
    for query in judgments:
        ranked = rank(ranker, query, candidates.get(query), zero_score)
        lists[query] = [
            {"url": page.url, "title": page.title, "extract": page.extract} for page in ranked[:NUM_RESULTS]
        ]
    args.output.write_text(json.dumps(lists))


def run_queries(args) -> None:
    completer = Completer() if args.with_completions else None
    with open(args.output, "w") as output:
        for query in load_judgments():
            output.write(json.dumps({"query": query, "terms": query_terms(query, completer)}) + "\n")


def run():
    parser = ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    queries = commands.add_parser("queries", help="the pass-3 queries, for index-tool retrieve")
    queries.add_argument("output", type=Path)
    queries.add_argument("--with-completions", action="store_true", help="add the completions of the last term")
    queries.set_defaults(handler=run_queries)

    grid = commands.add_parser("grid", help="tantivy candidates for each combination of weights")
    grid.add_argument("index", type=Path)
    grid.add_argument("output_dir", type=Path)
    grid.add_argument("--queries", type=Path, required=True)
    grid.add_argument("--index-tool", type=Path, default=INDEX_TOOL)
    grid.add_argument("--limit", type=int, default=100)
    grid.add_argument("--title-boost", type=float, nargs="+", default=[1.0])
    grid.add_argument("--url-boost", type=float, nargs="+", default=[1.0])
    grid.add_argument("--extract-boost", type=float, nargs="+", default=[1.0])
    grid.add_argument("--phrase-boost", type=float, nargs="+", default=[0.0])
    grid.add_argument("--urls-only", action="store_true", help="enough for recall, not for ranking")
    grid.add_argument("--threads", type=int, default=2)
    grid.set_defaults(handler=run_grid)

    recall_parser = commands.add_parser("recall", help="recall@K of the relevant URLs, before ranking")
    recall_parser.add_argument("arms", type=Path, nargs="+")
    recall_parser.add_argument("--depths", type=int, nargs="+", default=list(RECALL_DEPTHS))
    recall_parser.set_defaults(handler=run_recall)

    bm25_help = "give the ranker tantivy's BM25 scores, rather than 0, as the TinyIndex gives for most pages"
    ndcg_parser = commands.add_parser("ndcg", help="pass-3 NDCG@10 after production's ranking")
    ndcg_parser.add_argument("baseline", type=Path)
    ndcg_parser.add_argument("arms", type=Path, nargs="*")
    ndcg_parser.add_argument("--bm25-score", action="store_true", help=bm25_help)
    ndcg_parser.set_defaults(handler=run_ndcg)

    tune = commands.add_parser("tune", help="choose a config by cross-validation")
    tune.add_argument("arms", type=Path, nargs="+")
    tune.add_argument("--metric", choices=["ndcg", "recall"], default="ndcg")
    tune.add_argument("--depth", type=int, default=100, help="the K of recall@K")
    tune.add_argument("--folds", type=int, default=5)
    tune.add_argument("--bm25-score", action="store_true", help=bm25_help)
    tune.set_defaults(handler=run_tune)

    lists = commands.add_parser("lists", help="ranked top tens for holistic_judge.py")
    lists.add_argument("arm", type=Path)
    lists.add_argument("output", type=Path)
    lists.add_argument("--bm25-score", action="store_true", help=bm25_help)
    lists.set_defaults(handler=run_lists)

    args = parser.parse_args()
    args.handler(args)


if __name__ == "__main__":
    run()
