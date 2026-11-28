"""IndexClient against the Rust index server, and what its callers do when it is unavailable."""

import os
from unittest.mock import patch

import httpx
import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.test import Client

from mwmbl import main
from mwmbl.indexer import index_batches, index_client
from mwmbl.indexer.index_batches import index_new_results_against_query
from mwmbl.indexer.index_client import IndexClient, IndexServerUnavailable, get_index_client
from mwmbl.models import ApiKey, generate_api_key
from mwmbl.tinysearchengine.indexer import Document, DocumentState, TinyIndex


@pytest.fixture
def client(index_server):
    return IndexClient(index_server.socket_path)


def test_indexed_documents_are_stored_once_and_retrieved(client):
    document = Document("Rust", "https://rust-lang.org/", "rust is a language", user_ids=[1], last_crawled=100)

    first = client.index_documents("main", [document])
    second = client.index_documents("main", [document])
    retrieved = client.retrieve("main", ["rust", "missing"])

    assert first.urls.stored == first.urls.new == {"https://rust-lang.org/"}
    assert second.urls.stored == {"https://rust-lang.org/"} and second.urls.new == set()
    assert first.new_page_doc_counts["rust"] == 1
    assert [(doc.url, doc.term, doc.user_ids) for doc in retrieved["rust"]] == [("https://rust-lang.org/", "rust", [1])]
    assert retrieved["missing"] == []


def test_batches_are_chunked_to_the_body_limit(client, monkeypatch):
    monkeypatch.setattr(index_client, "MAX_BODY_BYTES", 300)
    documents = [Document(f"Page {i}", f"https://example.com/{i}", "an example page") for i in range(20)]

    indexed = client.index_documents("main", documents)

    assert indexed.urls.new == {document.url for document in documents}


def test_index_pages_marks_the_term_synced(client, index_server):
    with TinyIndex(Document, index_server.index_path) as index:
        page = index.get_key_page_index("rust")
    document = Document("Rust", "https://rust-lang.org/", "rust", term="rust")

    counts = client.index_pages("main", {page: [document]}, mark_synced_term="rust")

    assert counts == {}
    [stored] = client.retrieve("main", ["rust"])["rust"]
    assert stored.state == DocumentState.SYNCED_WITH_MAIN_INDEX


def test_a_page_write_keeps_extra_and_conflicts_on_a_stale_version(client):
    documents, version = client.read_page("main", 3)
    written = [{"title": "Rust", "url": "https://rust-lang.org/", "extract": "", "term": "rust", "extra": [1, "x"]}]

    assert documents == []
    assert client.write_page("main", 3, written, version) == 1
    assert client.write_page("main", 3, [], version) is None
    [stored] = client.read_page("main", 3)[0]
    assert (stored["url"], stored["extra"]) == ("https://rust-lang.org/", [1, "x"])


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

    assert client.retrieve("main", ["rust"]) == {"rust": []}
    assert len(requests) == 3


def test_a_timeout_is_not_retried():
    client, requests = _mock_client(httpx.ReadTimeout("no answer"))

    with pytest.raises(IndexServerUnavailable):
        client.index_documents("main", [Document("Rust", "https://rust-lang.org/", "rust")])
    assert len(requests) == 1


def test_requests_fail_once_the_retries_run_out(tmp_path, monkeypatch):
    monkeypatch.setattr(index_client, "RETRY_SECONDS", 0.1)
    monkeypatch.setattr(index_client, "FIRST_BACKOFF_SECONDS", 0.01)

    with pytest.raises(IndexServerUnavailable):
        IndexClient(str(tmp_path / "missing.sock")).retrieve("main", ["rust"])


def test_the_budgets_fit_inside_the_worker_timeout():
    # Room is left for the rest of POST /crawler/results, such as the upload to storage.
    assert index_client.RETRY_SECONDS + index_client.TIMEOUT_SECONDS <= main.WORKER_TIMEOUT_SECONDS - 30


def test_a_forked_process_makes_its_own_client(index_server):
    parent_client = get_index_client()

    pid = os.fork()
    if pid == 0:
        os._exit(0 if get_index_client() is not parent_client else 1)
    _, status = os.waitpid(pid, 0)

    assert os.waitstatus_to_exitcode(status) == 0
    assert get_index_client() is parent_client


@pytest.mark.django_db
def test_post_results_answers_503_while_the_index_server_is_unavailable(tmp_path, settings, monkeypatch):
    settings.RUN_INDEX_SERVER = True
    settings.INDEX_SERVER_SOCKET = str(tmp_path / "missing.sock")
    monkeypatch.setattr(index_client, "RETRY_SECONDS", 0.1)
    monkeypatch.setattr(index_client, "FIRST_BACKOFF_SECONDS", 0.01)
    user = get_user_model().objects.create_user(username="heron", email="heron@example.com", password="x")
    EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
    raw_key, key_hash = generate_api_key()
    ApiKey.objects.create(user=user, key=key_hash, name="Crawl", scopes=[ApiKey.Scope.CRAWL])
    results = [{"url": "https://example.com/", "title": "t", "extract": "e", "links": []}]

    with patch("mwmbl.crawler.app.upload_object") as upload_object:
        response = Client().post(
            "/api/v1/crawler/results",
            content_type="application/json",
            data={"results": results},
            HTTP_X_API_KEY=raw_key,
        )

    assert response.status_code == 503, response.content
    upload_object.assert_not_called()


def test_index_pages_writes_through_the_server_when_it_runs(index_server, settings, monkeypatch):
    settings.RUN_INDEX_SERVER = True
    monkeypatch.delattr(index_batches, "_store_pages")
    document = Document("Rust", "https://rust-lang.org/", "rust is a language")

    new_urls = index_new_results_against_query([document], "rust", index_server.index_path)

    assert new_urls == {"https://rust-lang.org/"}
    [stored] = get_index_client().retrieve("main", ["rust"])["rust"]
    assert stored.url == "https://rust-lang.org/"
