"""The same batches indexed by the old Python path and through the Rust index server."""

import math
from unittest.mock import patch

import fakeredis
import pytest
from conftest import INDEX_SERVER_NUM_PAGES, INDEX_SERVER_PAGE_SIZE

from mwmbl.indexer.blacklist_providers import StaticBlacklistProvider
from mwmbl.indexer.blacklist_snapshot import SnapshotBlacklist
from mwmbl.indexer.index_batches import index_documents
from mwmbl.tinysearchengine.indexer import Document, TinyIndex


def _batch(user_id, last_crawled, documents):
    return [
        Document(title, url, extract, user_ids=[user_id], last_crawled=last_crawled)
        for title, url, extract in documents
    ]


BATCHES = [
    _batch(
        1,
        1000,
        [
            ("Rust Programming Language", "https://www.rust-lang.org/", "A language empowering everyone"),
            ("Welcome to Python", "https://www.python.org/", "Python is a programming language"),
            ("Router admin", "http://192.168.1.1/admin", "the router admin page"),
            ("Broken link", "not a url", "an unparseable url"),
            ("Bad site", "https://bad.example/page", "a blacklisted page"),
            ("Empty page", "https://empty.example.com/", ""),
        ],
    ),
    _batch(
        2,
        2000,
        [
            ("Rust Language", "https://www.rust-lang.org/", "Rust is a language empowering everyone"),
            ("Welcome to Python", "https://www.python.org/", ""),
            ("Empty page", "https://empty.example.com/", ""),
            ("Welcome to Python", "https://python.example.org/", "Python mirror"),
            ("Router admin", "http://192.168.1.1/admin", "the router admin page again"),
        ],
    ),
    _batch(
        1,
        3000,
        [
            ("Rust", "https://www.rust-lang.org/", "first copy"),
            ("Rust", "https://www.rust-lang.org/", "second copy"),
        ],
    ),
]


@pytest.fixture
def python_index_path(tmp_path):
    path = str(tmp_path / "python.tinysearch")
    TinyIndex.create(Document, path, num_pages=INDEX_SERVER_NUM_PAGES, page_size=INDEX_SERVER_PAGE_SIZE)
    return path


def _agreements(indexed):
    return sorted((agreement._asdict() for agreement in indexed.agreements), key=lambda agreement: agreement["url"])


def _pages(index_path):
    with TinyIndex(Document, index_path) as index:
        return [[document.as_tuple() for document in index.get_page(page)] for page in range(index.num_pages)]


def test_the_server_indexes_batches_as_python_does(index_server, python_index_path, settings):
    """Scores within a few ulps can order differently (Rust ranks in f32), and Python fails
    on netlocs urlparse rejects, so the batches have neither - see the plan's PR 7."""
    blacklist = SnapshotBlacklist(
        built_in_rules=StaticBlacklistProvider({"bad.example"}), redis_client=fakeredis.FakeRedis()
    )

    with patch("mwmbl.indexer.index_batches.get_snapshot_blacklist", return_value=blacklist):
        for batch in BATCHES:
            settings.RUN_INDEX_SERVER = False
            expected = index_documents(batch, python_index_path)
            settings.RUN_INDEX_SERVER = True
            actual = index_documents(batch, index_server.index_path)

            assert actual.urls == expected.urls
            assert actual.new_page_doc_counts == expected.new_page_doc_counts
            for actual_agreement, expected_agreement in zip(_agreements(actual), _agreements(expected), strict=True):
                for field, value in expected_agreement.items():
                    if isinstance(value, float):
                        assert math.isclose(actual_agreement[field], value, rel_tol=1e-6), field
                    else:
                        assert actual_agreement[field] == value, field

    assert _pages(index_server.index_path) == _pages(python_index_path)
