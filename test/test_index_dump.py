"""Full dumps of the index to B2, against moto's S3. See mwmbl.indexer.dump."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

import boto3
import httpx
import pytest
import sentry_sdk.crons.decorator
from botocore.exceptions import ResponseStreamingError
from django.core.cache import cache
from django.core.handlers.wsgi import WSGIHandler
from django.core.management import call_command
from django.test import Client
from moto import mock_aws

# Loaded here, as they open the main index, so that the first request doesn't load them
# after the `pages` fixture has pointed the main index at a test's.
import mwmbl.urls  # noqa: F401
from mwmbl.indexer import dump
from mwmbl.indexer.dump import (
    IndexPagesSource,
    ServedIndexReader,
    dump_index,
    dump_settings_from_environment,
    list_dumps,
    pages_source_from_environment,
    restore_index,
)
from mwmbl.indexer.index_client import IndexServerUnavailable
from mwmbl.management.commands import dump_index as dump_index_command
from mwmbl.tinysearchengine import search
from mwmbl.tinysearchengine.indexer import METADATA_SIZE, Document, TinyIndex

NUM_PAGES = 4000
PAGE_SIZE = 4096
PUBLIC_URL = "https://dumps.example.com"
BUCKET = "index-dumps"


@pytest.fixture
def index_path():
    with TemporaryDirectory() as temp_dir:
        path = Path(temp_dir) / "index.tinysearch"
        TinyIndex.create(Document, str(path), num_pages=NUM_PAGES, page_size=PAGE_SIZE)
        with TinyIndex(Document, path, "w") as index:
            with index.page(3) as page:
                page.store([Document("Title", "https://example.com/", "Extract")])
        # Incompressible bytes over most of the file, so the upload really is multipart.
        with open(path, "r+b") as index_file:
            index_file.seek(METADATA_SIZE + 100 * PAGE_SIZE)
            index_file.write(os.urandom(3000 * PAGE_SIZE))
        yield path


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    # S3's minimum part size, so the ~16 MB test index goes up in several parts.
    monkeypatch.setattr(dump, "MIN_PART_SIZE", 5 * 1024 * 1024)
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket=BUCKET)
        yield s3


TOKEN = "dump-token"


def _pages_source(transport: httpx.BaseTransport, token: str = TOKEN) -> IndexPagesSource:
    return IndexPagesSource(
        httpx.Client(transport=transport, base_url="http://testserver", headers={"Authorization": f"Bearer {token}"})
    )


@pytest.fixture
def pages(index_path, settings) -> IndexPagesSource:
    """Reads the pages through the web app's endpoint and the index's own server, as the
    dump cron does, with the main index pointed at the test's."""
    settings.DATA_PATH, settings.INDEX_NAME = str(index_path.parent), index_path.name
    settings.INDEX_DUMP_READ_TOKEN = TOKEN
    return _pages_source(httpx.WSGITransport(app=WSGIHandler()))


def test_restore_gives_back_the_index_byte_for_byte(index_path, client, pages):
    key = dump_index(client, BUCKET, index_path, pages)

    restored_path = index_path.with_name("restored.tinysearch")
    restore_index(client, BUCKET, key, restored_path)

    assert restored_path.read_bytes() == index_path.read_bytes()
    with TinyIndex(Document, restored_path) as restored:
        assert [document.url for document in restored.get_page(3)] == ["https://example.com/"]


def test_restore_reads_across_many_ranges(index_path, client, monkeypatch, pages):
    # An odd size, so ranges end in the middle of zstd blocks.
    monkeypatch.setattr(dump, "DOWNLOAD_RANGE_SIZE", 1_000_003)
    key = dump_index(client, BUCKET, index_path, pages)

    restored_path = index_path.with_name("restored.tinysearch")
    restore_index(client, BUCKET, key, restored_path)

    assert restored_path.read_bytes() == index_path.read_bytes()


class _FailingBody:
    def read(self):
        raise ResponseStreamingError(error="connection reset")


def _fail_ranges(client, monkeypatch, failures: int):
    """Make the body of the first `failures` ranged GETs fail part-way through reading."""
    get_object = client.get_object
    remaining = [failures]

    def flaky_get_object(**kwargs):
        response = get_object(**kwargs)
        if "Range" in kwargs and remaining[0] > 0:
            remaining[0] -= 1
            response["Body"] = _FailingBody()
        return response

    monkeypatch.setattr(client, "get_object", flaky_get_object)
    monkeypatch.setattr(dump, "RANGE_RETRY_SECONDS", 0)


def test_restore_retries_a_range_whose_body_fails(index_path, client, monkeypatch, pages):
    key = dump_index(client, BUCKET, index_path, pages)
    _fail_ranges(client, monkeypatch, failures=dump.RANGE_ATTEMPTS - 1)

    restored_path = index_path.with_name("restored.tinysearch")
    restore_index(client, BUCKET, key, restored_path)

    assert restored_path.read_bytes() == index_path.read_bytes()


class _ShortBody:
    def __init__(self, body):
        self._body = body

    def read(self):
        return self._body.read()[:-1]


def test_restore_retries_a_range_that_comes_back_short(index_path, client, monkeypatch, pages):
    key = dump_index(client, BUCKET, index_path, pages)
    get_object = client.get_object
    shortened = []

    def short_get_object(**kwargs):
        response = get_object(**kwargs)
        if "Range" in kwargs and not shortened:
            shortened.append(kwargs["Range"])
            response["Body"] = _ShortBody(response["Body"])
        return response

    monkeypatch.setattr(client, "get_object", short_get_object)
    monkeypatch.setattr(dump, "RANGE_RETRY_SECONDS", 0)

    restored_path = index_path.with_name("restored.tinysearch")
    restore_index(client, BUCKET, key, restored_path)

    assert shortened
    assert restored_path.read_bytes() == index_path.read_bytes()


def test_a_failed_restore_removes_what_it_wrote(index_path, client, monkeypatch, pages):
    key = dump_index(client, BUCKET, index_path, pages)
    _fail_ranges(client, monkeypatch, failures=dump.RANGE_ATTEMPTS)

    restored_path = index_path.with_name("restored.tinysearch")
    with pytest.raises(ResponseStreamingError):
        restore_index(client, BUCKET, key, restored_path)
    assert not restored_path.exists()
    assert not restored_path.with_name("restored.tinysearch.partial").exists()


def test_restore_writes_over_what_a_killed_restore_left(index_path, client, pages):
    key = dump_index(client, BUCKET, index_path, pages)
    restored_path = index_path.with_name("restored.tinysearch")
    restored_path.with_name("restored.tinysearch.partial").write_bytes(b"left by a killed restore")

    restore_index(client, BUCKET, key, restored_path)

    assert restored_path.read_bytes() == index_path.read_bytes()


def _flaky_source(pages, failures: list, monkeypatch) -> IndexPagesSource:
    """A source whose requests give each response in `failures` in turn, and then read
    through `pages` as normal."""
    monkeypatch.setattr(dump, "READ_RETRY_SECONDS", 0)
    real = httpx.WSGITransport(app=WSGIHandler())

    def handle(request):
        if failures:
            return failures.pop(0)
        return real.handle_request(request)

    return _pages_source(httpx.MockTransport(handle))


@pytest.mark.parametrize(
    "failure", [httpx.Response(502), httpx.Response(200, content=b"short")], ids=["error", "short"]
)
def test_reading_retries_a_request_that_fails(index_path, client, pages, monkeypatch, failure):
    source = _flaky_source(pages, [failure] * (dump.READ_ATTEMPTS - 1), monkeypatch)

    key = dump_index(client, BUCKET, index_path, source)

    restored_path = index_path.with_name("restored.tinysearch")
    restore_index(client, BUCKET, key, restored_path)
    assert restored_path.read_bytes() == index_path.read_bytes()


def test_reading_fails_once_the_retries_run_out(index_path, pages, monkeypatch):
    source = _flaky_source(pages, [httpx.Response(502)] * dump.READ_ATTEMPTS, monkeypatch)

    with pytest.raises(httpx.HTTPStatusError):
        ServedIndexReader(index_path, source).read()


def test_reading_does_not_retry_a_refusal(index_path, pages, monkeypatch):
    failures = [httpx.Response(401), httpx.Response(401)]
    source = _flaky_source(pages, failures, monkeypatch)

    with pytest.raises(httpx.HTTPStatusError):
        ServedIndexReader(index_path, source).read()
    assert len(failures) == 1


def _get_pages(query: str, token: str = TOKEN):
    return Client().get(f"/api/v1/search/dumps/pages?{query}", HTTP_AUTHORIZATION=f"Bearer {token}")


def test_the_pages_endpoint_serves_the_pages_uncached(index_path, pages):
    response = _get_pages("start=3&count=2")

    assert response.status_code == 200
    assert response["Cache-Control"] == "no-store"
    with open(index_path, "rb") as index_file:
        index_file.seek(METADATA_SIZE + 3 * PAGE_SIZE)
        assert response.content == index_file.read(2 * PAGE_SIZE)


@pytest.mark.parametrize("token", ["", "wrong"])
def test_the_pages_endpoint_needs_the_token(pages, token):
    response = _get_pages("start=0&count=1", token)

    assert response.status_code == 401


def test_the_pages_endpoint_refuses_everyone_without_a_token_set(pages, settings):
    settings.INDEX_DUMP_READ_TOKEN = None

    response = _get_pages("start=0&count=1", "None")

    assert response.status_code == 401


@pytest.mark.parametrize(
    "query",
    [
        "start=-1&count=1",
        "start=0&count=0",
        f"start=0&count={dump.PAGES_PER_REQUEST + 1}",
        f"start={NUM_PAGES - 1}&count=2",
    ],
)
def test_the_pages_endpoint_refuses_a_bad_range(pages, query):
    assert _get_pages(query).status_code == 404


def test_the_pages_endpoint_answers_503_while_the_index_server_is_unavailable(pages, monkeypatch):
    def unavailable(index_path):
        raise IndexServerUnavailable("/v1/read: connection refused")

    monkeypatch.setattr(search, "client_for", unavailable)

    assert _get_pages("start=0&count=1").status_code == 503


def test_manifest_describes_the_dump(index_path, client, pages):
    key = dump_index(client, BUCKET, index_path, pages)

    manifest = json.loads(client.get_object(Bucket=BUCKET, Key=key + ".json")["Body"].read())
    assert manifest["num_pages"] == NUM_PAGES
    assert manifest["page_size"] == PAGE_SIZE
    assert manifest["size"] == index_path.stat().st_size
    assert manifest["license"] == "CC-BY-NC-SA-4.0"


def test_a_restore_that_does_not_match_its_manifest_is_not_put_in_place(index_path, client, pages):
    key = dump_index(client, BUCKET, index_path, pages)
    manifest = json.loads(client.get_object(Bucket=BUCKET, Key=key + ".json")["Body"].read())
    manifest["sha256"] = "0" * 64
    client.put_object(Bucket=BUCKET, Key=key + ".json", Body=json.dumps(manifest).encode("utf8"))

    restored_path = index_path.with_name("restored.tinysearch")
    with pytest.raises(ValueError, match="does not match its manifest"):
        restore_index(client, BUCKET, key, restored_path)
    assert not restored_path.exists()
    assert not restored_path.with_name("restored.tinysearch.partial").exists()


def test_restore_will_not_overwrite_an_existing_file(index_path, client, pages):
    key = dump_index(client, BUCKET, index_path, pages)

    with pytest.raises(FileExistsError):
        restore_index(client, BUCKET, key, index_path)


@pytest.fixture
def dump_environment(monkeypatch, client):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    # An AWS endpoint rather than B2's, so moto answers it.
    monkeypatch.setenv("MWMBL_DUMP_ENDPOINT_URL", "https://s3.us-east-1.amazonaws.com")
    monkeypatch.setenv("MWMBL_DUMP_KEY_ID", "testing")
    monkeypatch.setenv("MWMBL_DUMP_APPLICATION_KEY", "testing")
    monkeypatch.setenv("MWMBL_DUMP_BUCKET", BUCKET)
    monkeypatch.setenv("MWMBL_DUMP_SOURCE_URL", "https://api.example.com")
    monkeypatch.setenv("MWMBL_DUMP_READ_TOKEN", TOKEN)


def test_dump_settings_come_from_the_environment(dump_environment):
    _, bucket = dump_settings_from_environment()
    source = pages_source_from_environment()

    assert bucket == BUCKET
    assert source._http.base_url == "https://api.example.com"
    assert source._http.headers["Authorization"] == f"Bearer {TOKEN}"


@pytest.fixture
def command_pages(pages, monkeypatch):
    monkeypatch.setattr(dump_index_command, "pages_source_from_environment", lambda: pages)


def test_the_commands_dump_and_restore_the_index(index_path, dump_environment, command_pages, capsys):
    call_command("dump_index")
    key = capsys.readouterr().out.strip().rsplit(" ", 1)[-1]
    restored_path = index_path.with_name("restored.tinysearch")
    call_command("restore_index", key, str(restored_path))

    assert f"Restored {key} to {restored_path}" in capsys.readouterr().out
    assert restored_path.read_bytes() == index_path.read_bytes()


def _put_earlier_dump(client) -> str:
    key = "index/index.tinysearch/full/2020-01-01T000000Z.zst"
    client.put_object(Bucket=BUCKET, Key=key, Body=b"dump")
    manifest = {"started": "2020-01-01T00:00:00+00:00", "finished": "2020-01-01T01:00:00+00:00"}
    client.put_object(Bucket=BUCKET, Key=key + ".json", Body=json.dumps(manifest).encode("utf8"))
    return key


def test_list_dumps_gives_finished_dumps_newest_first(index_path, client, pages):
    key = dump_index(client, BUCKET, index_path, pages)
    earlier_key = _put_earlier_dump(client)
    client.put_object(Bucket=BUCKET, Key="index/index.tinysearch/full/2030-01-01T000000Z.zst", Body=b"unfinished")

    dumps = list_dumps(client, BUCKET, PUBLIC_URL)

    assert [listed["key"] for listed in dumps] == [key, earlier_key]
    latest = dumps[0]
    assert latest["url"] == f"{PUBLIC_URL}/{key}"
    assert latest["manifest_url"] == f"{PUBLIC_URL}/{key}.json"
    assert latest["compressed_size"] == client.head_object(Bucket=BUCKET, Key=key)["ContentLength"]
    assert latest["size"] == index_path.stat().st_size


def test_the_dumps_endpoint_lists_the_dumps_and_caches_them(index_path, client, dump_environment, monkeypatch, pages):
    monkeypatch.setenv("MWMBL_DUMP_PUBLIC_URL", PUBLIC_URL)
    cache.delete(dump.DUMPS_CACHE_KEY)
    key = dump_index(client, BUCKET, index_path, pages)

    response = Client().get("/api/v1/search/dumps")
    _put_earlier_dump(client)
    cached_response = Client().get("/api/v1/search/dumps")
    cache.delete(dump.DUMPS_CACHE_KEY)

    assert response.status_code == 200
    assert [listed["key"] for listed in response.json()] == [key]
    assert response.json()[0]["url"] == f"{PUBLIC_URL}/{key}"
    assert response.json()[0]["license"] == "CC-BY-NC-SA-4.0"
    assert cached_response.json() == response.json()


@pytest.fixture
def check_ins(monkeypatch):
    recorded = []

    def record_check_in(**check_in):
        recorded.append(check_in)
        return f"check-in-{len(recorded)}"

    monkeypatch.setattr(sentry_sdk.crons.decorator, "capture_checkin", record_check_in)
    return recorded


def test_the_dump_command_checks_in_with_sentry(dump_environment, command_pages, check_ins):
    call_command("dump_index")

    statuses = [check_in["status"] for check_in in check_ins]
    assert statuses == ["in_progress", "ok"]
    assert all(check_in["monitor_slug"] == "dump-index" for check_in in check_ins)


def test_a_failed_dump_checks_in_as_an_error(dump_environment, command_pages, settings, check_ins):
    settings.INDEX_NAME = "missing.tinysearch"

    with pytest.raises(FileNotFoundError):
        call_command("dump_index")

    assert [check_in["status"] for check_in in check_ins] == ["in_progress", "error"]


def test_the_monitor_schedule_matches_the_cron_entry():
    app_json = json.loads((Path(__file__).parent.parent / "app.json").read_text())
    (cron_entry,) = [entry for entry in app_json["cron"] if entry["command"].endswith("manage.py dump_index")]

    assert dump_index_command.MONITOR_CONFIG["schedule"]["value"] == cron_entry["schedule"]
