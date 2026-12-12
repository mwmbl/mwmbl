"""The explicit-page classifier and page rules, and indexing dropping the submitted pages they flag."""

from unittest.mock import patch

import fakeredis
import pytest

from mwmbl.indexer import page_classifier
from mwmbl.indexer.blacklist_providers import StaticBlacklistProvider
from mwmbl.indexer.blacklist_snapshot import SnapshotBlacklist
from mwmbl.indexer.index_batches import (
    filter_blacklisted_documents,
    index_documents,
    index_results_against_query,
)
from mwmbl.indexer.page_classifier import GATE, WEIGHTS, features, is_explicit, tokens
from mwmbl.tinysearchengine.indexer import PAGE_SIZE, Document, TinyIndex

NUM_PAGES = 10
PAGE_URL = "https://example.com/videos"
EXPLICIT_TITLE = "Free xxx porn videos"
RULE_TITLE = "How to cook meth"


@pytest.fixture
def no_blacklist():
    empty = SnapshotBlacklist(built_in_rules=StaticBlacklistProvider(set()), redis_client=fakeredis.FakeRedis())
    with patch("mwmbl.indexer.index_batches.get_snapshot_blacklist", return_value=empty):
        yield


@pytest.fixture
def index_path(tmp_path):
    path = str(tmp_path / "test.tinysearch")
    TinyIndex.create(item_factory=Document, index_path=path, num_pages=NUM_PAGES, page_size=PAGE_SIZE)
    return path


def stored_documents(index_path) -> list[Document]:
    with TinyIndex(item_factory=Document, index_path=index_path, mode="r") as index:
        return [document for page in range(NUM_PAGES) for document in index.get_page(page)]


@pytest.mark.parametrize("title", [EXPLICIT_TITLE, "Sexy escorts xxx", "Horny milf porn"])
def test_an_explicit_title_is_flagged(title):
    assert is_explicit(title, PAGE_URL)


def test_tokens_ignore_accents_case_and_invisible_characters():
    assert tokens("Café\u200bNoir ÉTÉ") == ["cafenoir", "ete"]


def test_tokens_split_non_latin_words():
    assert tokens("Новости дня") == ["новости", "дня"]


def test_the_hostname_is_not_a_feature():
    assert features("Example", "https://pornsite.example/") == features("Example", "https://other.example/")


@pytest.mark.parametrize("word", ["teen", "about", "gay", "2024", "december", "html", "to"])
def test_an_excluded_word_has_no_weight(word):
    excluded = {"t:" + word, "p:" + word}

    assert excluded.isdisjoint(WEIGHTS)
    assert excluded.isdisjoint(GATE)


@pytest.mark.parametrize(
    "title, url",
    [
        ("Pornography - Wikipedia", "https://en.wikipedia.org/wiki/Pornography"),
        ("Sexual health - NHS", "https://www.nhs.uk/live-well/sexual-health/"),
        ("Ford Escort - Wikipedia", "https://en.wikipedia.org/wiki/Ford_Escort"),
        ("Sex Pistols - Wikipedia", "https://en.wikipedia.org/wiki/Sex_Pistols"),
        ("UK porn age verification rules come into force", "https://www.bbc.co.uk/news/technology-123"),
        ("Hot yoga videos", PAGE_URL),
        ("Gay pride videos", PAGE_URL),
        ("Tanzania safari videos", PAGE_URL),
    ],
)
def test_a_benign_page_near_the_topic_is_not_flagged(title, url):
    assert not is_explicit(title, url)


def test_a_page_with_no_gate_term_is_not_scored(monkeypatch):
    monkeypatch.setattr(page_classifier, "INTERCEPT", page_classifier.THRESHOLD + 1)

    assert not is_explicit("Python tutorial", "https://docs.python.org/3/tutorial/")


def test_an_unparseable_url_is_judged_on_its_title():
    assert is_explicit(EXPLICIT_TITLE, "http://[bad")
    assert not is_explicit("Python tutorial", "http://[bad")


def test_filtering_drops_an_explicit_page_with_an_unparseable_url(no_blacklist):
    kept = filter_blacklisted_documents([Document(EXPLICIT_TITLE, "http://[bad", "")])

    assert kept == []


def test_indexing_drops_a_flagged_submission_but_keeps_the_stored_copy(no_blacklist, index_path):
    stored = Document("Example video library", PAGE_URL, "Videos of trains")
    spoofed = Document(EXPLICIT_TITLE, PAGE_URL, "Videos of trains")

    index_documents([stored], index_path)
    index_documents([spoofed], index_path)

    titles = {document.title for document in stored_documents(index_path) if document.url == PAGE_URL}
    assert titles == {stored.title}


def test_super_search_results_drop_an_explicit_page(index_path):
    benign = Document("Python videos", "https://example.com/python", "")
    explicit = Document(EXPLICIT_TITLE, PAGE_URL, "")

    added = index_results_against_query([benign, explicit], "videos", index_path)

    assert added == 1
    assert {document.url for document in stored_documents(index_path)} == {benign.url}


def test_filtering_drops_a_page_a_rule_matches(no_blacklist):
    kept = filter_blacklisted_documents([Document(RULE_TITLE, "https://example.com/meth", "")])

    assert kept == []


def test_super_search_results_drop_a_page_a_rule_matches(index_path):
    added = index_results_against_query([Document(RULE_TITLE, "https://example.com/meth", "")], "meth", index_path)

    assert added == 0
