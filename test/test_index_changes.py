"""Documents written to the search index are recorded in a Redis stream, for incremental dumps."""

import json
import os
import random
import string
from pathlib import Path
from unittest.mock import patch

import pytest
import redis

from mwmbl.indexer import index_changes
from mwmbl.indexer.index_changes import record_index_changes, register_index_change_recorder, stream_key
from mwmbl.tinysearchengine import indexer
from mwmbl.tinysearchengine.indexer import Document, TinyIndex

NUM_PAGES = 8


@pytest.fixture(autouse=True)
def no_store_listeners(monkeypatch):
    monkeypatch.setattr(indexer, "_store_listeners", {})


@pytest.fixture
def changes_redis(redis_cache, settings):
    settings.RECORD_INDEX_CHANGES = True
    client = redis.from_url(os.environ["TEST_REDIS_URL"], decode_responses=True)
    with patch.object(index_changes, "get_redis", return_value=client):
        yield client


def _create_index(directory, name):
    path = str(directory / name)
    TinyIndex.create(Document, path, num_pages=NUM_PAGES, page_size=4096)
    return path


@pytest.fixture
def main_index_path(tmp_path, settings):
    settings.RECORD_INDEX_CHANGES = True
    settings.DATA_PATH = str(tmp_path)
    path = _create_index(tmp_path, settings.INDEX_NAME)
    register_index_change_recorder()
    return path


def _document(url, score=1.0, extract="An extract"):
    return Document(title=f"Title of {url}", url=url, extract=extract, score=score, term="term")


def _store(index_path, page_index, documents):
    with TinyIndex(Document, index_path, "w") as index:
        with index.page(page_index) as page:
            return page.store(documents)


def _recorded(client, settings):
    entries = client.xrange(stream_key(settings.INDEX_NAME))
    return [(int(fields["page"]), json.loads(fields["doc"])) for _, fields in entries]


def test_the_recorder_is_registered_for_the_search_index(settings, tmp_path):
    settings.RECORD_INDEX_CHANGES = True
    settings.DATA_PATH = str(tmp_path)

    register_index_change_recorder()

    assert indexer._store_listeners == {str(tmp_path / settings.INDEX_NAME): [record_index_changes]}


def test_nothing_is_registered_when_recording_is_off(settings):
    settings.RECORD_INDEX_CHANGES = False

    register_index_change_recorder()

    assert indexer._store_listeners == {}


def test_new_documents_are_recorded(changes_redis, main_index_path, settings):
    documents = [_document("https://a.example"), _document("https://b.example")]

    _store(main_index_path, 3, documents)

    assert _recorded(changes_redis, settings) == [(3, list(document.as_tuple())) for document in documents]


def test_unchanged_documents_are_not_recorded_again(changes_redis, main_index_path, settings):
    first = _document("https://a.example")
    _store(main_index_path, 3, [first])
    changes_redis.delete(stream_key(settings.INDEX_NAME))

    second = _document("https://b.example")
    _store(main_index_path, 3, [first, second])

    assert _recorded(changes_redis, settings) == [(3, list(second.as_tuple()))]


def test_a_changed_document_is_recorded(changes_redis, main_index_path, settings):
    _store(main_index_path, 3, [_document("https://a.example", score=1.0)])
    changes_redis.delete(stream_key(settings.INDEX_NAME))

    rescored = _document("https://a.example", score=2.0)
    _store(main_index_path, 3, [rescored])

    assert _recorded(changes_redis, settings) == [(3, list(rescored.as_tuple()))]


def test_changes_made_in_place_to_the_page_documents_are_recorded(changes_redis, main_index_path, settings):
    _store(main_index_path, 3, [_document("https://a.example", score=1.0)])
    changes_redis.delete(stream_key(settings.INDEX_NAME))

    with TinyIndex(Document, main_index_path, "w") as index:
        with index.page(3) as page:
            page.documents[0].score = 2.0
            page.store(page.documents)

    assert _recorded(changes_redis, settings) == [(3, list(_document("https://a.example", score=2.0).as_tuple()))]


def test_documents_that_do_not_fit_on_the_page_are_not_recorded(changes_redis, main_index_path, settings):
    rng = random.Random(0)
    documents = [
        _document(f"https://{i}.example", extract="".join(rng.choices(string.ascii_letters, k=300))) for i in range(40)
    ]

    num_stored = _store(main_index_path, 3, documents)

    assert 0 < num_stored < len(documents)
    assert _recorded(changes_redis, settings) == [(3, list(document.as_tuple())) for document in documents[:num_stored]]


def test_other_indexes_are_not_recorded(changes_redis, main_index_path, settings):
    cache_path = _create_index(Path(main_index_path).parent, settings.EXTERNAL_CACHE_INDEX_NAME)

    _store(cache_path, 3, [_document("https://a.example")])

    assert changes_redis.keys("index-changes:*") == []


def test_an_index_with_the_search_index_name_elsewhere_is_not_recorded(changes_redis, main_index_path, settings):
    other_directory = Path(main_index_path).parent / "rebuild"
    other_directory.mkdir()
    other_path = _create_index(other_directory, settings.INDEX_NAME)

    _store(other_path, 3, [_document("https://a.example")])

    assert changes_redis.keys("index-changes:*") == []


def test_user_ids_extended_in_place_are_recorded(changes_redis, main_index_path, settings):
    document = Document(title="Title", url="https://a.example", extract="Extract", score=1.0, user_ids=[1])
    _store(main_index_path, 3, [document])
    changes_redis.delete(stream_key(settings.INDEX_NAME))

    with TinyIndex(Document, main_index_path, "w") as index:
        with index.page(3) as page:
            page.documents[0].user_ids.append(2)
            page.store(page.documents)

    assert [doc[6] for _, doc in _recorded(changes_redis, settings)] == [[1, 2]]


def test_a_symlinked_data_path_is_recorded(changes_redis, tmp_path, settings):
    real_directory = tmp_path / "real"
    real_directory.mkdir()
    real_path = _create_index(real_directory, settings.INDEX_NAME)
    (tmp_path / "link").symlink_to(real_directory)
    settings.RECORD_INDEX_CHANGES = True
    settings.DATA_PATH = str(tmp_path / "link")
    register_index_change_recorder()

    document = _document("https://a.example")
    _store(real_path, 3, [document])

    assert _recorded(changes_redis, settings) == [(3, list(document.as_tuple()))]


def test_an_index_with_no_listener_takes_no_snapshot(main_index_path, settings):
    cache_path = _create_index(Path(main_index_path).parent, settings.EXTERNAL_CACHE_INDEX_NAME)
    _store(cache_path, 3, [_document("https://a.example")])

    with patch.object(indexer, "_comparable") as comparable:
        _store(cache_path, 3, [_document("https://b.example")])

    comparable.assert_not_called()


def test_a_redis_failure_does_not_fail_the_write(main_index_path, settings, caplog):
    # Nothing listens on port 1, so every command is a ConnectionError.
    unreachable = redis.from_url("redis://127.0.0.1:1/0")
    document = _document("https://a.example")

    with patch.object(index_changes, "get_redis", return_value=unreachable):
        num_stored = _store(main_index_path, 3, [document])

    assert num_stored == 1
    with TinyIndex(Document, main_index_path) as index:
        assert index.get_page(3) == [document]
    assert "Could not record 1 index changes on page 3" in caplog.text
