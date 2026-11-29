"""Change files replayed onto a restored index, against moto's S3. See mwmbl.indexer.index_changes_replay."""

import json
import os
from datetime import datetime, timezone
from itertools import islice
from unittest.mock import patch

import boto3
import pytest
import redis
from django.core.management import CommandError, call_command
from moto import mock_aws

from mwmbl.indexer import index_changes, index_changes_dump
from mwmbl.indexer.dump import dump_index
from mwmbl.indexer.index_changes import register_index_change_recorder, stream_key
from mwmbl.indexer.index_changes_dump import flush_index_changes
from mwmbl.indexer.index_changes_replay import replay_index_changes
from mwmbl.tinysearchengine import indexer
from mwmbl.tinysearchengine.indexer import Document, DocumentState, TinyIndex

BUCKET = "index-dumps"
PAGE = 3
# The ms of the first entry each test adds; the rest follow a second apart.
START_MS = 1_700_000_000_000
LONG_AGO = datetime(2000, 1, 1, tzinfo=timezone.utc)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("MWMBL_DUMP_ENDPOINT_URL", "https://s3.us-east-1.amazonaws.com")
    monkeypatch.setenv("MWMBL_DUMP_KEY_ID", "testing")
    monkeypatch.setenv("MWMBL_DUMP_APPLICATION_KEY", "testing")
    monkeypatch.setenv("MWMBL_DUMP_BUCKET", BUCKET)
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket=BUCKET)
        yield s3


@pytest.fixture
def changes_redis(redis_cache):
    return redis.from_url(os.environ["TEST_REDIS_URL"], decode_responses=True)


@pytest.fixture
def index_path(tmp_path, settings):
    path = tmp_path / settings.INDEX_NAME
    TinyIndex.create(Document, str(path), num_pages=8, page_size=4096)
    return path


def _document(url, term="term", extract="An extract", state=None):
    return Document(title=f"Title of {url}", url=url, extract=extract, score=1.0, term=term, state=state)


def _flush(changes_redis, client, settings, documents, start_second=0, page=PAGE) -> str:
    """Record these documents a second apart and flush them as one change file."""
    for n, document in enumerate(documents):
        fields = {"page": page, "doc": json.dumps(document.as_tuple())}
        changes_redis.xadd(stream_key(settings.INDEX_NAME), fields, id=f"{START_MS + (start_second + n) * 1000}-0")
    return flush_index_changes(changes_redis, client, BUCKET, settings.INDEX_NAME)


def _replay(client, settings, index_path, since=LONG_AGO) -> int:
    return replay_index_changes(client, BUCKET, settings.INDEX_NAME, index_path, since)


def _urls(index_path, page=PAGE):
    with TinyIndex(Document, index_path) as index:
        return [document.url for document in index.get_page(page)]


def test_changes_are_applied_in_order(changes_redis, client, settings, index_path):
    _flush(changes_redis, client, settings, [_document("https://a.example"), _document("https://b.example")])
    _flush(changes_redis, client, settings, [_document("https://c.example", term="other")], start_second=2)
    _flush(changes_redis, client, settings, [_document("https://d.example")], start_second=3, page=5)

    assert _replay(client, settings, index_path) == 4

    assert sorted(_urls(index_path)) == ["https://a.example", "https://b.example", "https://c.example"]
    assert _urls(index_path, page=5) == ["https://d.example"]


def test_a_newer_write_of_a_url_replaces_the_older_under_any_term(changes_redis, client, settings, index_path):
    with TinyIndex(Document, index_path, "w") as index:
        with index.page(PAGE) as page:
            page.store([_document("https://a.example", extract="Old"), _document("https://b.example")])
    _flush(changes_redis, client, settings, [_document("https://a.example", extract="Middle")])
    _flush(changes_redis, client, settings, [_document("https://a.example", term="other", extract="New")], 1)

    _replay(client, settings, index_path)

    with TinyIndex(Document, index_path) as index:
        stored = {(document.url, document.term, document.extract) for document in index.get_page(PAGE)}
    assert stored == {("https://a.example", "other", "New"), ("https://b.example", "term", "An extract")}


def test_overlapping_change_files_are_applied_once(changes_redis, client, settings, index_path):
    # A flush that uploaded but failed before trimming: the next one uploads its entries again.
    with patch.object(changes_redis, "xtrim"):
        _flush(changes_redis, client, settings, [_document("https://a.example")])
    _flush(changes_redis, client, settings, [_document("https://b.example")], start_second=1)

    assert _replay(client, settings, index_path) == 2


def test_a_file_cut_short_by_another_flush_skips_no_later_entries(changes_redis, client, settings, index_path):
    # A flush that another trimmed under it: its manifest's last_id is past its last entry.
    read_entries = index_changes_dump._read_entries
    with (
        patch.object(changes_redis, "xtrim"),
        patch.object(index_changes_dump, "_read_entries", lambda *args: islice(read_entries(*args), 1)),
    ):
        _flush(changes_redis, client, settings, [_document("https://a.example"), _document("https://b.example")])
    _flush(changes_redis, client, settings, [_document("https://c.example")], start_second=2)

    assert _replay(client, settings, index_path) == 3


def test_change_files_ending_before_since_are_skipped(changes_redis, client, settings, index_path):
    _flush(changes_redis, client, settings, [_document("https://a.example")])
    _flush(changes_redis, client, settings, [_document("https://b.example")], start_second=10)
    since = datetime.fromtimestamp((START_MS + 5000) / 1000, tz=timezone.utc)

    _replay(client, settings, index_path, since)

    assert _urls(index_path) == ["https://b.example"]


def test_change_files_without_a_manifest_are_skipped(changes_redis, client, settings, index_path):
    key = _flush(changes_redis, client, settings, [_document("https://a.example")])
    client.delete_object(Bucket=BUCKET, Key=key + ".json")

    assert _replay(client, settings, index_path) == 0


def test_a_change_file_that_does_not_match_its_manifest_raises(changes_redis, client, settings, index_path):
    key = _flush(changes_redis, client, settings, [_document("https://a.example")])
    manifest = json.loads(client.get_object(Bucket=BUCKET, Key=key + ".json")["Body"].read())
    client.put_object(Bucket=BUCKET, Key=key + ".json", Body=json.dumps(manifest | {"sha256": "0" * 64}))

    with pytest.raises(ValueError, match="does not match its manifest"):
        _replay(client, settings, index_path)
    assert _urls(index_path) == []


def test_curated_documents_go_first(changes_redis, client, settings, index_path):
    curated = _document("https://curated.example", state=DocumentState.ORGANIC_APPROVED)
    _flush(changes_redis, client, settings, [_document("https://a.example"), curated])

    _replay(client, settings, index_path)

    assert _urls(index_path) == ["https://curated.example", "https://a.example"]


def test_replaying_onto_the_search_index_does_not_record_it_again(
    changes_redis, client, settings, index_path, monkeypatch
):
    _flush(changes_redis, client, settings, [_document("https://a.example")])
    monkeypatch.setattr(indexer, "_store_listeners", {})
    settings.RECORD_INDEX_CHANGES = True
    settings.DATA_PATH = str(index_path.parent)
    register_index_change_recorder()

    with patch.object(index_changes, "get_redis", return_value=changes_redis):
        assert _replay(client, settings, index_path) == 1

    assert changes_redis.xlen(stream_key(settings.INDEX_NAME)) == 0


def test_restore_with_changes_replays_those_since_the_dump(changes_redis, client, settings, index_path):
    _flush(changes_redis, client, settings, [_document("https://before.example")])
    dump_key = dump_index(client, BUCKET, index_path)
    # After the dump started, whatever the clock says now.
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    changes_redis.xadd(
        stream_key(settings.INDEX_NAME),
        {"page": PAGE, "doc": json.dumps(_document("https://after.example").as_tuple())},
        id=f"{now_ms + 1000}-0",
    )
    flush_index_changes(changes_redis, client, BUCKET, settings.INDEX_NAME)
    restored_path = index_path.with_name("restored") / settings.INDEX_NAME
    restored_path.parent.mkdir()

    call_command("restore_index", dump_key, str(restored_path), with_changes=True)

    assert _urls(restored_path) == ["https://after.example"]


def test_the_replay_command_takes_a_since_time(changes_redis, client, settings, index_path):
    _flush(changes_redis, client, settings, [_document("https://a.example")])

    call_command("replay_index_changes", str(index_path), "--since", "2000-01-01T00:00:00+00:00")

    assert _urls(index_path) == ["https://a.example"]


def test_the_replay_command_needs_a_time_zone(client, index_path):
    with pytest.raises(CommandError, match="time zone"):
        call_command("replay_index_changes", str(index_path), "--since", "2000-01-01T00:00:00")
