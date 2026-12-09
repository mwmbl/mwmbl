"""The tantivy cutover evaluation: recall, pass-3 NDCG, cross-validation and ranking."""

import json

import pytest

from mwmbl.rankeval.evaluation.tantivy_eval import (
    Candidates,
    cross_validate,
    load_candidates,
    load_judgments,
    ndcg_at_10,
    production_ranker,
    rank,
    recall,
    recall_scores,
    to_document,
    zero_scores,
)


def test_judgments_keep_the_best_grade_of_urls_that_normalise_alike(tmp_path):
    path = tmp_path / "judgments.jsonl"
    lines = [
        {"query": "rust", "url": "https://www.rust-lang.org/", "overall": 3},
        {"query": "rust", "url": "https://rust-lang.org", "overall": 9},
        {"query": "go", "url": "https://go.dev/", "overall": 0},
    ]
    path.write_text("\n".join(json.dumps(line) for line in lines))

    judgments = load_judgments(path)

    assert judgments == {"rust": {"rust-lang.org": 9}, "go": {"go.dev": 0}}


def test_recall_counts_relevant_urls_found_within_the_depth():
    graded = {"a.com": 8, "b.com": 4, "c.com": 3}

    assert recall(["https://x.com/", "https://a.com/", "https://b.com/"], graded, 2) == 0.5
    assert recall(["https://x.com/", "https://a.com/", "https://b.com/"], graded, 3) == 1.0
    assert recall(["https://a.com/"], {"c.com": 3}, 10) is None


def test_recall_scores_leave_out_queries_with_nothing_relevant():
    judgments = {"q1": {"a.com": 8}, "q2": {"b.com": 1}, "q3": {"c.com": 9}}
    candidates = Candidates({"q1": [{"url": "https://a.com/"}]}, from_tinyindex=False)

    assert recall_scores(candidates, judgments, 10) == {"q1": 1.0, "q3": 0.0}


def test_ndcg_counts_unjudged_results_as_zero_and_reports_the_judged_share():
    graded = {"a.com": 10, "b.com": 5}

    perfect, perfect_judged = ndcg_at_10(["https://a.com/", "https://b.com/"], graded)
    unjudged_first, judged = ndcg_at_10(
        ["https://x.com/", "https://a.com/", "https://b.com/", "https://y.com/"], graded
    )
    repeated, _ = ndcg_at_10(["https://a.com/", "https://www.a.com"], graded)

    assert perfect == pytest.approx(1.0)
    assert perfect_judged == 1.0
    assert 0 < unjudged_first < 1
    assert judged == 0.5
    assert repeated < perfect, "a URL repeated under another spelling gains nothing"


def test_cross_validation_picks_on_the_other_folds():
    queries = [f"q{number}" for number in range(10)]
    scores = {
        "good": {query: 0.8 for query in queries},
        "bad": {query: 0.2 for query in queries},
    }

    held_out, chosen = cross_validate(scores, num_folds=5)

    assert chosen == ["good"] * 5
    assert held_out == scores["good"]


def test_cross_validation_scores_a_query_a_config_missed_as_zero():
    scores = {"only": {"q1": 1.0}, "other": {"q2": 0.5}}

    held_out, _ = cross_validate(scores, num_folds=2)

    assert set(held_out) == {"q1", "q2"}


def test_candidates_load_by_query(tmp_path):
    path = tmp_path / "arm.jsonl"
    path.write_text(json.dumps({"query": "rust", "results": [{"url": "https://a.com/", "score": 1.0}]}) + "\n")

    candidates = load_candidates(path)

    assert candidates.get("rust") == [{"url": "https://a.com/", "score": 1.0}]
    assert candidates.get("go") == []
    assert zero_scores(candidates, bm25_score=False)
    assert not zero_scores(candidates, bm25_score=True)


def test_candidates_load_with_line_separators_in_their_text(tmp_path):
    path = tmp_path / "arm.jsonl"
    result = {"url": "https://a.com/", "extract": "One\u2028two\x1cthree", "score": 1.0}
    path.write_text(json.dumps({"query": "rust", "results": [result]}, ensure_ascii=False) + "\n")

    assert load_candidates(path).get("rust") == [result]


def test_production_candidates_keep_their_scores(tmp_path):
    path = tmp_path / "production.jsonl"
    path.write_text(json.dumps({"query": "rust", "retriever": "tinyindex", "results": []}) + "\n")

    assert not zero_scores(load_candidates(path), bm25_score=False)


def test_tantivy_results_become_documents_with_or_without_their_score():
    result = {"url": "https://a.com/", "title": "A", "extract": "About a", "score": 12.5, "source": None}

    assert to_document(result, zero_score=False).score == 12.5
    assert to_document(result, zero_score=True).score == 0.0
    assert to_document(result, zero_score=True).state is None


def test_ranking_orders_the_candidates_with_the_production_model():
    results = [
        {"url": f"https://example{number}.com/", "title": title, "extract": extract, "score": 1.0, "source": None}
        for number, (title, extract) in enumerate(
            [
                ("Cooking pasta at home", "Recipes for dinner"),
                ("Rust programming language", "Rust is a fast, safe systems programming language"),
                ("Rust programming language", "Rust is a fast, safe systems programming language"),
            ]
        )
    ]

    ranked = rank(production_ranker(), "rust programming language", results, zero_score=False)

    urls = [page.url for page in ranked]
    assert urls[0] in {"https://example1.com/", "https://example2.com/"}
    assert len(urls) == len(set(urls))
    assert set(urls) <= {result["url"] for result in results}
