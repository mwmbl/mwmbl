"""Batch indexing through the Rust index server, with RUN_INDEX_SERVER on."""

from unittest.mock import patch

import fakeredis
import pytest

from mwmbl.indexer import index_batches
from mwmbl.indexer.blacklist_providers import StaticBlacklistProvider
from mwmbl.indexer.blacklist_snapshot import SnapshotBlacklist
from mwmbl.indexer.index_batches import index_documents, index_new_results_against_query
from mwmbl.indexer.index_client import get_index_client
from mwmbl.tinysearchengine.indexer import Document


def _batch(user_id, last_crawled, documents):
    return [
        Document(title, url, extract, user_ids=[user_id], last_crawled=last_crawled)
        for title, url, extract in documents
    ]


@pytest.fixture
def blacklist():
    blacklist = SnapshotBlacklist(
        built_in_rules=StaticBlacklistProvider({"bad.example"}), redis_client=fakeredis.FakeRedis()
    )
    with patch("mwmbl.indexer.index_batches.get_snapshot_blacklist", return_value=blacklist):
        yield


@pytest.fixture
def server_on(index_server, settings, blacklist):
    settings.RUN_INDEX_SERVER = True
    return index_server


def test_batches_store_their_urls_and_name_the_last_author(server_on):
    _, index_path = server_on
    first = _batch(
        1,
        1000,
        [
            ("Rust Programming Language", "https://www.rust-lang.org/", "A language empowering everyone"),
            ("Welcome to Python", "https://www.python.org/", "Python is a programming language"),
            ("Router admin", "http://192.168.1.1/admin", "the router admin page"),
            ("Broken link", "not a url", "an unparseable url"),
            ("Bad site", "https://bad.example/page", "a blacklisted page"),
        ],
    )
    second = _batch(2, 2000, [("Rust Language", "https://www.rust-lang.org/", "Rust is a language")])
    third = _batch(3, 3000, [("Rust", "https://www.rust-lang.org/", "Rust, again")])

    indexed = [index_documents(batch, index_path) for batch in (first, second, third)]

    assert indexed[0].urls.stored == indexed[0].urls.new == {"https://www.rust-lang.org/", "https://www.python.org/"}
    assert indexed[0].agreements == []
    assert indexed[1].urls.new == set()
    assert [(agreement.url, agreement.existing_user_id) for agreement in indexed[1].agreements] == [
        ("https://www.rust-lang.org/", 1)
    ]
    assert [agreement.existing_user_id for agreement in indexed[2].agreements] == [2]
    retrieved = get_index_client().retrieve(["admin", "unparseable", "blacklisted"])
    assert retrieved == {"admin": [], "unparseable": [], "blacklisted": []}


def test_index_pages_writes_through_the_server(server_on, monkeypatch):
    _, index_path = server_on
    monkeypatch.delattr(index_batches, "_store_pages")
    document = Document("Rust", "https://rust-lang.org/", "rust is a language")

    new_urls = index_new_results_against_query([document], "rust", index_path)

    assert new_urls == {"https://rust-lang.org/"}
    [stored] = get_index_client().retrieve(["rust"])["rust"]
    assert stored.url == "https://rust-lang.org/"


def test_a_file_the_server_does_not_serve_cannot_be_written(blacklist, settings, tmp_path):
    settings.RUN_INDEX_SERVER = True
    settings.DATA_PATH, settings.INDEX_NAME = str(tmp_path), "index.tinysearch"
    document = Document("Rust", "https://rust-lang.org/", "rust is a language")

    with pytest.raises(ValueError, match="serves"):
        index_documents([document], str(tmp_path / "other.tinysearch"))
