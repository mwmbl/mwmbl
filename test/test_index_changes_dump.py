"""The index change stream flushed to B2 as change files. See mwmbl.indexer.index_changes_dump."""

import hashlib
import json
import os
from pathlib import Path

import boto3
import pytest
import redis
import sentry_sdk.crons.decorator
import zstandard
from django.core.management import call_command
from moto import mock_aws

from mwmbl.indexer import index_changes_dump
from mwmbl.indexer.dump import list_dumps
from mwmbl.indexer.index_changes import stream_key
from mwmbl.indexer.index_changes_dump import flush_index_changes
from mwmbl.management.commands import dump_index_changes as dump_index_changes_command
from mwmbl.tinysearchengine.indexer import Document

BUCKET = "index-dumps"
INDEX_NAME = "index.tinysearch"
KEY = stream_key(INDEX_NAME)


@pytest.fixture
def changes_redis(redis_cache):
    return redis.from_url(os.environ["TEST_REDIS_URL"], decode_responses=True)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    # An AWS endpoint rather than B2's, so moto answers it.
    monkeypatch.setenv("MWMBL_DUMP_ENDPOINT_URL", "https://s3.us-east-1.amazonaws.com")
    monkeypatch.setenv("MWMBL_DUMP_KEY_ID", "testing")
    monkeypatch.setenv("MWMBL_DUMP_APPLICATION_KEY", "testing")
    monkeypatch.setenv("MWMBL_DUMP_BUCKET", BUCKET)
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket=BUCKET)
        yield s3


def _document(url):
    return Document(title=f"Title of {url}", url=url, extract="An extract", score=1.0, term="term")


def _add(changes_redis, entry_id, page, url):
    fields = {"page": page, "doc": json.dumps(_document(url).as_tuple())}
    return changes_redis.xadd(KEY, fields, id=entry_id)


def _keys(client):
    return [listed["Key"] for listed in client.list_objects_v2(Bucket=BUCKET).get("Contents", [])]


def _read(client, key) -> bytes:
    return zstandard.ZstdDecompressor().stream_reader(client.get_object(Bucket=BUCKET, Key=key)["Body"]).read()


def test_a_flush_uploads_every_entry_and_a_manifest(changes_redis, client, monkeypatch):
    monkeypatch.setattr(index_changes_dump, "READ_BATCH_SIZE", 2)
    urls = [f"https://{n}.example" for n in range(5)]
    ids = [_add(changes_redis, f"1700000000{n}00-{n}", n, url) for n, url in enumerate(urls)]

    key = flush_index_changes(changes_redis, client, BUCKET, INDEX_NAME)

    assert key == "index/index.tinysearch/changes/1700000000000-0000000000_1700000000400-0000000004.jsonl.zst"
    assert sorted(_keys(client)) == [key, key + ".json"]
    content = _read(client, key)
    lines = [json.loads(line) for line in content.decode("utf8").splitlines()]
    assert lines == [
        {"id": entry_id, "page": page, "doc": list(_document(url).as_tuple())}
        for page, (entry_id, url) in enumerate(zip(ids, urls))
    ]
    assert Document(*lines[0]["doc"]) == _document(urls[0])
    manifest = json.loads(client.get_object(Bucket=BUCKET, Key=key + ".json")["Body"].read())
    assert manifest | {"started": None, "finished": None} == {
        "index_name": INDEX_NAME,
        "first_id": ids[0],
        "last_id": ids[-1],
        "count": 5,
        "size": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
        "first_timestamp": "2023-11-14T22:13:20+00:00",
        "last_timestamp": "2023-11-14T22:13:20.400000+00:00",
        "started": None,
        "finished": None,
        "license": "CC-BY-NC-SA-4.0",
        "license_url": "https://creativecommons.org/licenses/by-nc-sa/4.0/",
    }


def test_a_flush_trims_what_it_uploaded_and_keeps_entries_added_since(changes_redis, client, monkeypatch):
    _add(changes_redis, "1000-0", 1, "https://a.example")
    _add(changes_redis, "1000-1", 2, "https://b.example")
    upload_fileobj = client.upload_fileobj

    def add_then_upload(*args, **kwargs):
        # The same ms as the last entry read, so only the sequence number tells them apart.
        _add(changes_redis, "1000-2", 3, "https://c.example")
        upload_fileobj(*args, **kwargs)

    monkeypatch.setattr(client, "upload_fileobj", add_then_upload)

    key = flush_index_changes(changes_redis, client, BUCKET, INDEX_NAME)

    assert key.endswith("/0000000001000-0000000000_0000000001000-0000000001.jsonl.zst")
    assert [entry_id for entry_id, _ in changes_redis.xrange(KEY)] == ["1000-2"]


def test_change_files_sort_in_time_order(changes_redis, client):
    _add(changes_redis, "9-10", 1, "https://a.example")
    first_key = flush_index_changes(changes_redis, client, BUCKET, INDEX_NAME)
    _add(changes_redis, "10-2", 1, "https://b.example")
    second_key = flush_index_changes(changes_redis, client, BUCKET, INDEX_NAME)

    assert first_key < second_key
    assert changes_redis.xlen(KEY) == 0


def test_an_empty_stream_uploads_nothing(changes_redis, client):
    assert flush_index_changes(changes_redis, client, BUCKET, INDEX_NAME) is None
    assert _keys(client) == []


def test_a_flush_overtaken_by_another_uploads_nothing(changes_redis, client, monkeypatch):
    _add(changes_redis, "1000-0", 1, "https://a.example")
    xrevrange = changes_redis.xrevrange

    def xrevrange_then_flush_elsewhere(*args, **kwargs):
        latest = xrevrange(*args, **kwargs)
        changes_redis.xtrim(KEY, minid="1000-1", approximate=False)
        return latest

    monkeypatch.setattr(changes_redis, "xrevrange", xrevrange_then_flush_elsewhere)

    assert flush_index_changes(changes_redis, client, BUCKET, INDEX_NAME) is None
    assert _keys(client) == []


def test_a_failed_upload_leaves_the_stream_as_it_was(changes_redis, client, monkeypatch):
    _add(changes_redis, "1000-0", 1, "https://a.example")

    def fail_upload(*args, **kwargs):
        raise ConnectionError("B2 is down")

    monkeypatch.setattr(client, "upload_fileobj", fail_upload)

    with pytest.raises(ConnectionError):
        flush_index_changes(changes_redis, client, BUCKET, INDEX_NAME)
    assert [entry_id for entry_id, _ in changes_redis.xrange(KEY)] == ["1000-0"]
    assert _keys(client) == []


def test_list_dumps_leaves_out_change_files(changes_redis, client):
    _add(changes_redis, "1000-0", 1, "https://a.example")
    flush_index_changes(changes_redis, client, BUCKET, INDEX_NAME)
    full_key = "index/index.tinysearch/full/2020-01-01T000000Z.zst"
    client.put_object(Bucket=BUCKET, Key=full_key, Body=b"dump")
    manifest = {"started": "2020-01-01T00:00:00+00:00"}
    client.put_object(Bucket=BUCKET, Key=full_key + ".json", Body=json.dumps(manifest).encode("utf8"))

    dumps = list_dumps(client, BUCKET, "https://dumps.example.com")

    assert [listed["key"] for listed in dumps] == [full_key]


@pytest.fixture
def check_ins(monkeypatch):
    recorded = []

    def record_check_in(**check_in):
        recorded.append(check_in)
        return f"check-in-{len(recorded)}"

    monkeypatch.setattr(sentry_sdk.crons.decorator, "capture_checkin", record_check_in)
    return recorded


def test_the_command_flushes_and_checks_in_with_sentry(changes_redis, client, settings, check_ins, capsys):
    settings.REDIS_URL = os.environ["TEST_REDIS_URL"]
    _add(changes_redis, "1000-0", 1, "https://a.example")

    call_command("dump_index_changes", "--index-name", INDEX_NAME)

    assert "Flushed index changes to index/index.tinysearch/changes/" in capsys.readouterr().out
    assert changes_redis.xlen(KEY) == 0
    assert [check_in["status"] for check_in in check_ins] == ["in_progress", "ok"]
    assert all(check_in["monitor_slug"] == "dump-index-changes" for check_in in check_ins)


def test_the_monitor_schedule_matches_the_cron_entry():
    app_json = json.loads((Path(__file__).parent.parent / "app.json").read_text())
    (cron_entry,) = [entry for entry in app_json["cron"] if entry["command"].endswith("manage.py dump_index_changes")]

    assert dump_index_changes_command.MONITOR_CONFIG["schedule"]["value"] == cron_entry["schedule"]
