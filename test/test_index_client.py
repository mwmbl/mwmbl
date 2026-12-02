"""IndexClient against the Rust index server."""

import httpx
import pytest

from mwmbl.indexer import index_client
from mwmbl.indexer.index_client import IndexClient, IndexServerUnavailable
from mwmbl.tinysearchengine.indexer import Document, DocumentState, TinyIndex


@pytest.fixture
def client(index_server):
    socket_path, _ = index_server
    return IndexClient(socket_path)


def test_indexed_documents_are_stored_once_and_retrieved(client):
    document = Document("Rust", "https://rust-lang.org/", "rust is a language", user_ids=[1], last_crawled=100)

    first = client.index_documents([document])
    second = client.index_documents([document])
    retrieved = client.retrieve(["rust", "missing"])

    assert first.urls.stored == first.urls.new == {"https://rust-lang.org/"}
    assert second.urls.stored == {"https://rust-lang.org/"} and second.urls.new == set()
    assert first.new_page_doc_counts["rust"] == 1
    assert [(doc.url, doc.term, doc.user_ids) for doc in retrieved["rust"]] == [("https://rust-lang.org/", "rust", [1])]
    assert retrieved["missing"] == []


def test_index_pages_marks_the_term_synced(client, index_server):
    _, index_path = index_server
    with TinyIndex(Document, index_path) as index:
        page = index.get_key_page_index("rust")
    document = Document("Rust", "https://rust-lang.org/", "rust", term="rust")

    counts = client.index_pages({page: [document]}, mark_synced_term="rust")

    assert counts == {}
    [stored] = client.retrieve(["rust"])["rust"]
    assert stored.state == DocumentState.SYNCED_WITH_MAIN_INDEX


def test_remove_takes_a_url_off_its_term(client):
    rust = Document("Rust", "https://rust-lang.org/", "rust is a language")
    client.index_documents([rust])

    assert client.remove([("rust", "https://rust-lang.org/"), ("rust", "https://missing.example/")]) == 1
    assert client.retrieve(["rust"]) == {"rust": []}


def _mock_client(*outcomes) -> tuple[IndexClient, list[httpx.Request]]:
    """A client whose requests meet the outcomes in turn: a response, or an error to raise."""
    remaining = iter(outcomes)
    requests = []

    def handle(request):
        requests.append(request)
        outcome = next(remaining)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    client = IndexClient("/nonexistent.sock")
    client.client = httpx.Client(transport=httpx.MockTransport(handle), base_url="http://x")
    return client, requests


def test_requests_are_retried_while_the_server_is_unavailable(monkeypatch):
    monkeypatch.setattr(index_client, "FIRST_BACKOFF_SECONDS", 0.01)
    client, requests = _mock_client(
        httpx.Response(503, text="no lock yet"),
        httpx.ReadError("stale pooled connection"),
        httpx.Response(200, json={"results": {"rust": []}}),
    )

    assert client.retrieve(["rust"]) == {"rust": []}
    assert len(requests) == 3


def test_a_timeout_is_not_retried():
    client, requests = _mock_client(httpx.ReadTimeout("no answer"))

    with pytest.raises(IndexServerUnavailable):
        client.index_documents([Document("Rust", "https://rust-lang.org/", "rust")])
    assert len(requests) == 1


def test_requests_fail_once_the_retries_run_out(tmp_path, monkeypatch):
    monkeypatch.setattr(index_client, "RETRY_SECONDS", 0.1)
    monkeypatch.setattr(index_client, "FIRST_BACKOFF_SECONDS", 0.01)

    with pytest.raises(IndexServerUnavailable):
        IndexClient(str(tmp_path / "missing.sock")).retrieve(["rust"])
