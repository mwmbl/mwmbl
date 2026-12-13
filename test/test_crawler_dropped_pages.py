"""Pages crawlers report dropping from a full submission queue, and the admin page showing them."""

from datetime import date, timedelta
from unittest.mock import DEFAULT, MagicMock, patch

import fakeredis
import pytest
from django.contrib.auth import get_user_model

from mwmbl.crawler import dropped_pages
from mwmbl.crawler.batch import MAX_DROPPED_PAGES
from mwmbl.crawler.dropped_pages import KEPT_DAYS, DroppedPagesDay, read_dropped_pages, record_dropped_pages
from mwmbl.crawler.stats import StatsManager
from mwmbl.indexer.index_client import IndexServerUnavailable
from mwmbl.models import ApiKey, generate_api_key
from mwmbl.utils import utc_today

User = get_user_model()

RESULTS_URL = "/api/v1/crawler/results"
PAGE_URL = "/admin/dropped-pages/"
TODAY = date(2026, 12, 12)


@pytest.fixture
def fake_redis(monkeypatch):
    client = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(dropped_pages, "get_redis", lambda: client)
    return client


@pytest.fixture
def crawl_key(db):
    user = User.objects.create_user(username="alice", password="test-password")
    raw_key, key_hash = generate_api_key()
    ApiKey.objects.create(user=user, key=key_hash, name="Crawl key", scopes=[ApiKey.Scope.CRAWL])
    return raw_key


def _post_results(client, crawl_key, index_documents=DEFAULT, **fields):
    payload = {"results": [{"url": "https://example.com/a", "title": "t", "extract": "e"}]} | fields
    with (
        patch("mwmbl.crawler.app.index_documents", index_documents),
        patch("mwmbl.crawler.app.upload_object", return_value="fake/path.json.gz") as upload_object,
        patch("mwmbl.crawler.app.stats_manager", StatsManager(fakeredis.FakeRedis(decode_responses=True))),
        patch("mwmbl.crawler.app.record_agreements"),
        patch("mwmbl.crawler.worst_agreements.record_worst_agreements"),
        patch("mwmbl.crawler.app.utc_today", return_value=TODAY),
    ):
        response = client.post(RESULTS_URL, content_type="application/json", data=payload, HTTP_X_API_KEY=crawl_key)
    return response, upload_object


def test_a_day_sums_pages_and_counts_each_user_once(fake_redis):
    record_dropped_pages(fake_redis, 1, 30, TODAY)
    record_dropped_pages(fake_redis, 1, 20, TODAY)
    record_dropped_pages(fake_redis, 2, 5, TODAY)
    record_dropped_pages(fake_redis, 3, 7, TODAY - timedelta(days=2))

    days = read_dropped_pages(fake_redis, TODAY)

    assert len(days) == KEPT_DAYS
    assert days[0] == DroppedPagesDay(TODAY, users=2, pages=55, top_user_id=1, top_user_pages=50)
    assert days[1] == DroppedPagesDay(TODAY - timedelta(days=1), users=0, pages=0, top_user_id=None, top_user_pages=0)
    assert days[2] == DroppedPagesDay(TODAY - timedelta(days=2), users=1, pages=7, top_user_id=3, top_user_pages=7)


def test_submitted_results_record_the_pages_dropped_but_dont_publish_them(client, fake_redis, crawl_key):
    response, upload_object = _post_results(client, crawl_key, dropped_pages=12)

    assert response.status_code == 200
    assert read_dropped_pages(fake_redis, TODAY)[0].pages == 12
    uploaded = upload_object.call_args.args[0]
    assert uploaded.dropped_pages == 0


def test_the_pages_dropped_are_recorded_even_when_indexing_fails(client, fake_redis, crawl_key):
    failing_index = MagicMock(side_effect=IndexServerUnavailable("deploying"))

    response, _ = _post_results(client, crawl_key, index_documents=failing_index, dropped_pages=12)

    assert response.status_code == 503
    assert read_dropped_pages(fake_redis, TODAY)[0].pages == 12


def test_a_submission_without_dropped_pages_records_nothing(client, fake_redis, crawl_key):
    response, _ = _post_results(client, crawl_key)

    assert response.status_code == 200
    assert fake_redis.keys() == []


@pytest.mark.parametrize("dropped", [-1, MAX_DROPPED_PAGES + 1])
def test_out_of_range_counts_are_rejected(client, fake_redis, crawl_key, dropped):
    response, _ = _post_results(client, crawl_key, dropped_pages=dropped)

    assert response.status_code == 422
    assert fake_redis.keys() == []


def test_non_staff_are_redirected_to_login(client, db):
    response = client.get(PAGE_URL)

    assert response.status_code == 302
    assert "/admin/login/" in response.url


def test_staff_see_each_day(client, fake_redis, db):
    staff = User.objects.create_user(username="staff_member_1", password="correctpassword", is_staff=True)
    client.force_login(staff)
    record_dropped_pages(fake_redis, staff.id, 1234, utc_today())

    response = client.get(PAGE_URL)

    assert response.status_code == 200
    assert response.context["days"][0]["pages"] == 1234
    assert b"staff_member_1 (1,234)" in response.content
