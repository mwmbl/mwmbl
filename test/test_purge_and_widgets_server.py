"""Purge and widget cleanup through the Rust index server, with RUN_INDEX_SERVER on."""

from unittest.mock import patch

import fakeredis
import pytest

from mwmbl.indexer import index_batches
from mwmbl.indexer.blacklist_providers import StaticBlacklistProvider
from mwmbl.indexer.blacklist_snapshot import SnapshotBlacklist
from mwmbl.indexer.index import tokenize_document
from mwmbl.indexer.index_batches import (
    index_documents,
    index_pages,
    index_results_against_query,
    index_widget_documents,
)
from mwmbl.indexer.index_client import get_index_client
from mwmbl.indexer.purge_blacklisted import purge_documents_through_server
from mwmbl.management.commands.index_widgets import sync_widgets, widget_document
from mwmbl.tinysearchengine.indexer import Document, DocumentSource, TinyIndex
from mwmbl.widgets.spec import PROVIDERS_DIR, load_specs

BAD = Document("Bad page about apples", "https://bad.example/apples", "apples and oranges and bananas", score=1.0)
GOOD = Document("Good page about apples", "https://good.example/apples", "apples and oranges and bananas", score=1.0)
SPECS = [spec for spec in load_specs(PROVIDERS_DIR) if spec.site == "tannerd.net"]


@pytest.fixture
def server_on(index_server, settings, monkeypatch):
    settings.RUN_INDEX_SERVER = True
    # Nothing may open the index for writing while the server holds it.
    monkeypatch.delattr(index_batches, "_store_pages")
    blacklist = SnapshotBlacklist(
        built_in_rules=StaticBlacklistProvider({"bad.example"}), redis_client=fakeredis.FakeRedis()
    )
    with patch("mwmbl.indexer.index_batches.get_snapshot_blacklist", return_value=blacklist):
        _, index_path = index_server
        yield index_path


def all_documents(index_path) -> list[Document]:
    with TinyIndex(Document, index_path, "r") as index:
        return [document for page in range(index.num_pages) for document in index.get_page(page)]


def urls_in_index(index_path) -> set[str]:
    return {document.url for document in all_documents(index_path)}


def test_purge_removes_every_copy_and_leaves_other_documents(server_on):
    index_path = server_on
    # Filed by the server, under its own tokenizer, as crawled pages are.
    with patch("mwmbl.indexer.index_batches.get_snapshot_blacklist") as no_blacklist:
        no_blacklist.return_value.filter_blacklisted.return_value = set()
        no_blacklist.return_value.filter_blocked_urls.return_value = set()
        index_documents([BAD, GOOD], index_path)
    # A query term the document's own tokens don't include.
    assert "bananas apples" not in tokenize_document(BAD.url, BAD.title, BAD.extract, BAD.score).tokens
    index_results_against_query([BAD], "bananas apples", index_path)
    assert urls_in_index(index_path) == {BAD.url, GOOD.url}

    queued = Document(BAD.title, BAD.url, BAD.extract, score=BAD.score, term="bananas apples")
    num_removed = purge_documents_through_server(get_index_client(), [queued], lambda domain: True)

    assert num_removed == 1
    assert urls_in_index(index_path) == {GOOD.url}


def test_purge_re_checks_the_blacklist(server_on):
    index_path = server_on
    index_results_against_query([GOOD], "apples", index_path)

    num_removed = purge_documents_through_server(get_index_client(), [GOOD], lambda domain: False)

    assert num_removed == 0
    assert urls_in_index(index_path) == {GOOD.url}


def test_purge_task_goes_through_the_server(server_on, mocker):
    index_path = server_on
    index_results_against_query([BAD], "apples", index_path)
    mocker.patch("mwmbl.background.drain_purge_queue", return_value=[BAD])
    mocker.patch("mwmbl.background.queue_size", return_value=0)
    record = mocker.patch("mwmbl.background.stats_manager.record_blacklisted_removed")
    blacklist = mocker.patch("mwmbl.background.get_snapshot_blacklist").return_value
    blacklist.is_domain_blacklisted.return_value = True
    mocker.patch("mwmbl.background.TinyIndex", side_effect=AssertionError("opened the index"))

    from mwmbl.background import purge_blacklisted_from_queue

    purge_blacklisted_from_queue.now()

    record.assert_called_once_with(1)
    assert urls_in_index(index_path) == set()


def test_sync_removes_stale_widgets_and_keeps_crawled_documents(server_on, mocker):
    index_path = server_on
    mocker.patch("mwmbl.management.commands.index_widgets.TinyIndex", side_effect=AssertionError("opened the index"))
    key = widget_document(SPECS[0]).term
    crawled = Document("Crawled", "https://example.com/crawled", "text", term=key)
    with TinyIndex(Document, index_path, "r") as index:
        index_pages(index_path, {index.get_key_page_index(key): [crawled]})
    stale = Document("Gone, example.org", "https://example.org/tools/gone/", "gone calc", term="widget:calc gone")
    index_widget_documents([(stale, stale.term)], index_path)

    previous = {"widget:calc gone"}
    keys = sync_widgets(index_path, SPECS, lambda spec: spec.name != SPECS[1].name, previous)

    widgets = {d.url for d in all_documents(index_path) if d.source == DocumentSource.WIDGET}
    assert widgets == {spec.page_url for spec in SPECS if spec.name != SPECS[1].name}
    assert len(keys) == len(SPECS) - 1
    assert crawled.url in urls_in_index(index_path)

    keys = sync_widgets(index_path, SPECS, lambda spec: False, keys | {widget_document(SPECS[1]).term})
    assert keys == set()
    assert not [d for d in all_documents(index_path) if d.source == DocumentSource.WIDGET]
    assert crawled.url in urls_in_index(index_path)
