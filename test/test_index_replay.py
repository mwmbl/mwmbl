"""Replaying the crawl bucket's index writes into a restored dump (mwmbl.indexer.replay)."""

import gzip
import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import boto3
import httpx
import pytest
from allauth.account.models import EmailAddress
from django.core.management import call_command
from django.test import Client
from moto import mock_aws

from mwmbl.crawler import bucket
from mwmbl.indexer import index_batches, replay
from mwmbl.indexer.dump import IndexPagesSource, dump_index
from mwmbl.indexer.index_batches import index_documents
from mwmbl.indexer.index_client import serving
from mwmbl.indexer.staan_copies import COMBINED_SEARCH_FOLDER, STAAN_RESULTS
from mwmbl.models import SEED_CRAWLER_USERNAME, ApiKey, MwmblUser, generate_api_key
from mwmbl.settings import NUM_TITLE_CHARS
from mwmbl.tinysearchengine.indexer import METADATA_SIZE, Document, DocumentSource, TinyIndex

DUMP_STARTED = datetime(2024, 5, 6, 12, 0, 0, tzinfo=timezone.utc)
NUM_PAGES = 256


@pytest.fixture(autouse=True)
def replay_runs_its_own_server(only_the_main_index_served):
    pass


def create_index(path) -> str:
    with TinyIndex.create(Document, str(path), num_pages=NUM_PAGES, page_size=4096):
        pass
    return str(path)


def all_documents(index_path) -> set[tuple]:
    with TinyIndex(Document, index_path, "r") as index:
        return {
            (d.url, d.title, d.extract, tuple(d.user_ids or ()), d.last_crawled, d.source)
            for page in range(NUM_PAGES)
            for d in index.get_page(page)
        }


@pytest.fixture
def crawl_bucket(monkeypatch) -> dict[str, bytes]:
    """The crawl bucket, in memory, up to 2024-05-08."""
    objects = {}
    monkeypatch.setattr(bucket, "upload", lambda data, name: objects.__setitem__(name, data))
    monkeypatch.setattr(replay, "get_batches_for_prefix", lambda prefix: [k for k in objects if k.startswith(prefix)])
    monkeypatch.setattr(replay, "download", lambda name: objects[name])
    monkeypatch.setattr(replay, "utc_today", lambda: date(2024, 5, 8))
    monkeypatch.setattr(index_batches, "filter_blacklisted_documents", lambda documents: documents)
    return objects


@pytest.fixture
def crawler(db):
    user = MwmblUser.objects.create_user(username="crawler", email="crawler@example.com", password="x")
    raw_key, key_hash = generate_api_key()
    EmailAddress.objects.create(user=user, email=user.email, primary=True, verified=True)
    ApiKey.objects.create(user=user, key=key_hash, name="Crawl", scopes=[ApiKey.Scope.CRAWL])
    return user, raw_key


def upload_server_write(url: str, at: datetime, object_type: str, folder: str) -> list[Document]:
    documents = [Document(f"Server page {url}", url, "Written by the server.", source=DocumentSource.STAAN_INDEXED)]
    bucket.upload_indexed_documents(documents, at, folder, object_type)
    return documents


def upload_crawler_results(url: str, at: datetime, username: str, user_id: int | None):
    results = bucket.SubmittedResults(results=[{"url": url, "title": url, "extract": "!"}], user_id=user_id)
    bucket.upload_object(results, at, username, bucket.CRAWLER_RESULTS)


def replayed_urls(index_path: str, since: datetime, monkeypatch) -> list[list[str]]:
    calls = []
    monkeypatch.setattr(replay, "BATCH_DOCUMENTS", 1)
    monkeypatch.setattr(replay, "index_documents", lambda documents, path: calls.append([d.url for d in documents]))
    replay.replay_index_changes(index_path, since)
    return calls


def test_every_type_is_replayed_in_time_order(crawl_bucket, crawler, tmp_path, monkeypatch):
    user, _ = crawler
    upload_server_write("https://staan/", DUMP_STARTED + timedelta(days=1), STAAN_RESULTS, COMBINED_SEARCH_FOLDER)
    upload_crawler_results("https://crawled/", DUMP_STARTED + timedelta(seconds=5), user.username, user.id)
    upload_server_write("https://image/", DUMP_STARTED + timedelta(hours=1), bucket.IMAGE_RESULTS, "commons")
    upload_server_write("https://seed/", DUMP_STARTED, bucket.SEED_RESULTS, SEED_CRAWLER_USERNAME)

    calls = replayed_urls(create_index(tmp_path / "index"), DUMP_STARTED, monkeypatch)

    assert calls == [["https://seed/"], ["https://crawled/"], ["https://image/"], ["https://staan/"]]


def test_objects_before_the_margin_are_skipped(crawl_bucket, tmp_path, monkeypatch):
    since = DUMP_STARTED - replay.REPLAY_MARGIN
    for url, at in [
        ("https://day-before/", since - timedelta(days=1)),
        ("https://before/", since - timedelta(seconds=1)),
    ]:
        upload_server_write(url, at, STAAN_RESULTS, COMBINED_SEARCH_FOLDER)
    upload_server_write("https://at/", since, STAAN_RESULTS, COMBINED_SEARCH_FOLDER)

    assert replayed_urls(create_index(tmp_path / "index"), since, monkeypatch) == [["https://at/"]]


def test_server_writes_are_taken_only_from_their_own_folders(crawl_bucket, tmp_path, monkeypatch):
    for object_type in [bucket.SEED_RESULTS, bucket.IMAGE_RESULTS, STAAN_RESULTS]:
        upload_server_write(f"https://{object_type}/", DUMP_STARTED, object_type, "someone")

    assert replayed_urls(create_index(tmp_path / "index"), DUMP_STARTED, monkeypatch) == []
    crawl_bucket[f"1/v1/{DUMP_STARTED.date()}/results/someone/deeper/43200__0000abcd.json.gz"] = b""
    with pytest.raises(ValueError, match="not named as the server names uploads"):
        replay.list_objects(DUMP_STARTED)


def test_replay_indexes_what_the_endpoint_indexed(crawl_bucket, crawler, tmp_path, monkeypatch):
    user, raw_key = crawler
    live_path = create_index(tmp_path / "live")
    results = [
        {"url": "https://long/", "title": "T" * (NUM_TITLE_CHARS + 10), "extract": "Long."},
        {"url": "https://old/", "title": "Old", "extract": "Crawled earlier.", "last_crawled": 1_700_000_000},
    ]
    with (
        serving(live_path),
        patch("mwmbl.crawler.app.index_documents", lambda documents, path: index_documents(documents, live_path)),
        patch("mwmbl.crawler.app.stats_manager"),
        patch("mwmbl.crawler.app.record_agreements"),
        patch("mwmbl.crawler.app.worst_agreements.record_worst_agreements"),
    ):
        response = Client().post(
            "/api/v1/crawler/results", {"results": results}, content_type="application/json", HTTP_X_API_KEY=raw_key
        )
    assert response.status_code == 200
    ((key, data),) = crawl_bucket.items()
    assert json.loads(gzip.decompress(data))["user_id"] == user.id
    monkeypatch.setattr(replay, "utc_today", lambda: datetime.now(timezone.utc).date())
    restored_path = create_index(tmp_path / "restored")

    replay.replay_index_changes(restored_path, replay.parse_key(key).time)

    assert all_documents(restored_path) == all_documents(live_path)
    assert {document[3] for document in all_documents(restored_path)} == {(user.id,)}


def test_an_object_without_a_user_id_is_attributed_by_its_username(crawl_bucket, crawler, tmp_path):
    user, _ = crawler
    MwmblUser.objects.filter(pk=user.pk).update(date_joined=DUMP_STARTED - timedelta(days=1))
    upload_crawler_results("https://known/", DUMP_STARTED, user.username, None)
    upload_crawler_results("https://renamed/", DUMP_STARTED, "old-name", None)
    upload_crawler_results("https://name-taken-over/", DUMP_STARTED - timedelta(days=2), user.username, None)
    index_path = create_index(tmp_path / "index")

    replay.replay_index_changes(index_path, DUMP_STARTED - timedelta(days=2))

    assert {(d[0], d[3]) for d in all_documents(index_path)} == {
        ("https://known/", (user.id,)),
        ("https://renamed/", ()),
        ("https://name-taken-over/", ()),
    }


def test_a_failed_download_says_where_to_resume(crawl_bucket, tmp_path, monkeypatch):
    upload_server_write("https://first/", DUMP_STARTED, STAAN_RESULTS, COMBINED_SEARCH_FOLDER)
    upload_server_write("https://second/", DUMP_STARTED + timedelta(hours=1), STAAN_RESULTS, COMBINED_SEARCH_FOLDER)
    second_key = max(crawl_bucket)

    def download(name: str) -> bytes:
        if name == second_key:
            raise ConnectionError("The bucket went away")
        return crawl_bucket[name]

    monkeypatch.setattr(replay, "download", download)
    monkeypatch.setattr(replay, "BATCH_DOCUMENTS", 1)

    with pytest.raises(replay.ReplayFailed, match=re.escape(f"--since {DUMP_STARTED.isoformat()}")):
        replay.replay_index_changes(create_index(tmp_path / "index"), DUMP_STARTED)


def test_the_command_replays_since_a_time(crawl_bucket, tmp_path, capsys):
    documents = upload_server_write("https://staan/", DUMP_STARTED, STAAN_RESULTS, COMBINED_SEARCH_FOLDER)
    index_path = create_index(tmp_path / "index")

    call_command("replay_index_changes", index_path, "--since", DUMP_STARTED.isoformat())

    assert "Replayed 1 objects" in capsys.readouterr().out
    assert {d[0] for d in all_documents(index_path)} == {documents[0].url}


def file_pages(index_path: Path) -> IndexPagesSource:
    """Pages read straight from the file, as the web app's endpoint would serve them."""

    def handle(request: httpx.Request) -> httpx.Response:
        start, count = int(request.url.params["start"]), int(request.url.params["count"])
        with open(index_path, "rb") as index_file:
            index_file.seek(METADATA_SIZE + start * 4096)
            return httpx.Response(200, content=index_file.read(count * 4096))

    return IndexPagesSource(httpx.Client(transport=httpx.MockTransport(handle), base_url="http://testserver"))


def test_restore_with_changes_replays_since_the_dump_started(crawl_bucket, tmp_path, monkeypatch):
    for name in ["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "MWMBL_DUMP_KEY_ID", "MWMBL_DUMP_APPLICATION_KEY"]:
        monkeypatch.setenv(name, "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("MWMBL_DUMP_ENDPOINT_URL", "https://s3.us-east-1.amazonaws.com")
    monkeypatch.setenv("MWMBL_DUMP_BUCKET", "dumps")
    monkeypatch.setattr(replay, "utc_today", lambda: datetime.now(timezone.utc).date() + timedelta(days=1))
    index_path = Path(create_index(tmp_path / "index.tinysearch"))
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="dumps")
        key = dump_index(s3, "dumps", index_path, file_pages(index_path))
        after_the_dump = datetime.now(timezone.utc) + timedelta(seconds=1)
        upload_server_write("https://after/", after_the_dump, STAAN_RESULTS, COMBINED_SEARCH_FOLDER)
        restored_path = tmp_path / "restored.tinysearch"

        call_command("restore_index", key, str(restored_path), "--with-changes")

    assert {d[0] for d in all_documents(restored_path)} == {"https://after/"}
