"""IndexClient against the Rust index server, and what its callers do when it is unavailable."""

import os
from unittest.mock import MagicMock, patch

import httpx
import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.test import Client

from mwmbl.indexer import index_client
from mwmbl.indexer.index_client import IndexClient, IndexServerUnavailable, client_for, serving
from mwmbl.models import ApiKey, generate_api_key
from mwmbl.tinysearchengine.indexer import METADATA_SIZE, Document, DocumentState, TinyIndex


@pytest.fixture
def client(index_server):
    return client_for(index_server)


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
    index_path = index_server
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


def test_read_pages_gives_the_pages_as_they_are_in_the_file(client, index_server):
    client.index_documents([Document("Rust", "https://rust-lang.org/", "rust is a language")])

    read = client.read_pages(2, 5)

    with open(index_server, "rb") as index_file:
        index_file.seek(METADATA_SIZE + 2 * 4096)
        assert read == index_file.read(5 * 4096)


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


def test_a_forked_process_makes_its_own_client(index_server, monkeypatch):
    monkeypatch.setattr(index_client, "_served", {})
    parent_client = client_for(index_server)

    pid = os.fork()
    if pid == 0:
        os._exit(0 if client_for(index_server) is not parent_client else 1)
    _, status = os.waitpid(pid, 0)

    assert os.waitstatus_to_exitcode(status) == 0
    assert client_for(index_server) is parent_client


def test_an_index_no_server_serves_cannot_be_written(index_server, tmp_path, monkeypatch):
    monkeypatch.setattr(index_client, "_served", {})

    with pytest.raises(ValueError, match="No index server serves"):
        client_for(tmp_path / "other.tinysearch")


def test_serving_runs_a_server_on_the_file_for_the_block(tmp_path, monkeypatch):
    monkeypatch.setattr(index_client, "_served", {})
    index_path = tmp_path / "offline.tinysearch"
    TinyIndex.create(Document, str(index_path), num_pages=64, page_size=4096)

    with serving(index_path) as served_client:
        assert client_for(index_path) is served_client
        served_client.index_documents([Document("Rust", "https://rust-lang.org/", "rust is a language")])

    with pytest.raises(ValueError, match="No index server serves"):
        client_for(index_path)
    with TinyIndex(Document, str(index_path)) as index:
        assert [document.url for document in index.retrieve("rust")] == ["https://rust-lang.org/"]


def test_serving_says_when_its_server_exited_early(tmp_path, monkeypatch):
    monkeypatch.setattr(index_client, "_served", {})
    server = MagicMock()
    server.return_value.stop.return_value = False  # it had already exited
    monkeypatch.setattr(index_client, "IndexServer", server)

    with pytest.raises(IndexServerUnavailable, match="exited before the block ended"):
        with serving(tmp_path / "offline.tinysearch"):
            pass


def test_serving_keeps_the_blocks_own_error(tmp_path, monkeypatch):
    monkeypatch.setattr(index_client, "_served", {})
    server = MagicMock()
    server.return_value.stop.return_value = False
    monkeypatch.setattr(index_client, "IndexServer", server)

    with pytest.raises(RuntimeError, match="the replay failed"):
        with serving(tmp_path / "offline.tinysearch"):
            raise RuntimeError("the replay failed")
    server.return_value.stop.assert_called_once()


@pytest.mark.django_db
def test_post_results_answers_503_while_the_index_server_is_unavailable(tmp_path, settings, monkeypatch):
    monkeypatch.setattr(index_client, "_served", {})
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
