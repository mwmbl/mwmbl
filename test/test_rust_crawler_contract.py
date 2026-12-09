"""The results API as the Rust crawler speaks it.

`rust/crawler/fixtures/` holds a request exactly as the crawler serialises it and a response
it must be able to read, both pinned by the crawler's own tests (`src/batch.rs`). These tests
check the same files against the server's side, so a field renamed or retyped on either side
fails one of the two suites.
"""

import json
from pathlib import Path

from mwmbl.crawler.batch import PostResultsResponse, Result, Results

FIXTURES = Path(__file__).parent.parent / "rust" / "crawler" / "fixtures"


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def test_the_crawlers_request_is_valid_and_uses_only_fields_the_server_reads():
    request = load_fixture("results_request.json")

    results = Results.model_validate(request)

    assert set(request) <= set(Results.model_fields)
    assert set(request["results"][0]) <= set(Result.model_fields)
    assert results.crawler_version == "2.0.0"
    assert results.results[0].state is None
    assert results.include_new_items is False


def test_the_crawler_reads_the_response_the_server_sends():
    response = load_fixture("results_response.json")

    PostResultsResponse.model_validate(response)

    assert set(response) <= set(PostResultsResponse.model_fields)
