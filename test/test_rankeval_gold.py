"""The gold ranking a query is scored against.

The rankings dataset holds several scrapes of the same query, taken on different dates
and stored as consecutive rows under the one query - 1,135 of the 5,969 test queries.
Every harness that scores against it goes through gold_scores_for, so this is where the
"one query, one ranking" rule has to hold.
"""

import gzip
import json

import pandas as pd

from mwmbl.rankeval.dataset import extension_dataset
from mwmbl.rankeval.evaluation.evaluate import CLICK_PROPORTIONS, gold_scores_for, latest_ranking


def _rankings(rows):
    return pd.DataFrame(rows, columns=["query", "url", "rank", "date_retrieved"])


def test_latest_ranking_keeps_only_the_most_recent_scrape():
    rankings = _rankings(
        [
            ("piles", "https://old-first", 1, "2025-07-20"),
            ("piles", "https://old-second", 2, "2025-07-20"),
            ("piles", "https://new-first", 1, "2026-01-29"),
            ("piles", "https://new-second", 2, "2026-01-29"),
        ]
    )

    assert list(latest_ranking(rankings)["url"]) == ["https://new-first", "https://new-second"]


def test_latest_ranking_sorts_by_rank():
    rankings = _rankings(
        [
            ("piles", "https://second", 2, "2026-01-29"),
            ("piles", "https://first", 1, "2026-01-29"),
        ]
    )

    assert list(latest_ranking(rankings)["url"]) == ["https://first", "https://second"]


def test_gold_scores_ignore_an_earlier_scrape():
    # Without this the first ten rows would be the older scrape's, and a URL appearing in
    # both would take the weight of whichever row came second - the *worse* rank.
    rankings = _rankings(
        [
            ("piles", "https://nhs", 5, "2025-07-20"),
            ("piles", "https://nhs", 1, "2026-01-29"),
            ("piles", "https://mayo", 2, "2026-01-29"),
        ]
    )

    assert gold_scores_for(rankings) == {
        "https://nhs": CLICK_PROPORTIONS[0],
        "https://mayo": CLICK_PROPORTIONS[1],
    }


def test_latest_ranking_keeps_one_scrape_from_a_day_with_several_engines():
    rankings = pd.DataFrame(
        [
            ("piles", "https://bing-first", 1, "2026-12-19", "bing", 1000),
            ("piles", "https://bing-second", 2, "2026-12-19", "bing", 1000),
            ("piles", "https://yahoo-first", 1, "2026-12-19", "yahoo", 2000),
            ("piles", "https://yahoo-second", 2, "2026-12-19", "yahoo", 2000),
        ],
        columns=["query", "url", "rank", "date_retrieved", "engine", "scrape_timestamp"],
    )

    assert list(latest_ranking(rankings)["url"]) == ["https://yahoo-first", "https://yahoo-second"]


def test_gold_scores_drop_a_duplicate_url_keeping_the_best_rank():
    rankings = _rankings(
        [
            ("piles", "https://nhs", 1, "2026-01-29"),
            ("piles", "https://mayo", 2, "2026-01-29"),
            ("piles", "https://nhs", 3, "2026-01-29"),
        ]
    )

    assert gold_scores_for(rankings) == {
        "https://nhs": CLICK_PROPORTIONS[0],
        "https://mayo": CLICK_PROPORTIONS[1],
    }


def test_gold_scores_take_at_most_ten_results():
    rankings = _rankings([("piles", f"https://result-{i}", i, "2026-01-29") for i in range(1, 16)])

    scores = gold_scores_for(rankings)
    assert len(scores) == len(CLICK_PROPORTIONS)
    assert scores["https://result-1"] == CLICK_PROPORTIONS[0]
    assert "https://result-11" not in scores


def test_dataset_rows_record_the_engine_and_scrape_time(tmp_path, monkeypatch):
    scrape = tmp_path / "1" / "v1" / "2026-12-19" / "dataset" / "user" / "batch.json.gz"
    scrape.parent.mkdir(parents=True)
    result = {"title": "NHS", "url": "https://nhs", "extract": "Piles", "timestamp": 1}
    searches = [
        {"query": "piles", "results": [result], "timestamp": 1000, "engine": "yahoo"},
        {"query": "piles", "results": [result], "timestamp": 500},
    ]
    with gzip.open(scrape, "wt") as f:
        json.dump({"searchResults": searches}, f)
    monkeypatch.setattr(extension_dataset, "DOWNLOADS_DIR", tmp_path)

    rows = extension_dataset.create_dataset()

    assert list(rows["engine"]) == ["yahoo", None]
    assert list(rows["scrape_timestamp"]) == [1000, 500]
