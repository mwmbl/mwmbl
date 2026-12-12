"""Pages crawlers report dropping from a full submission queue, and the admin page showing them."""

from datetime import date, timedelta
from unittest.mock import patch

import fakeredis
import pytest
from django.contrib.auth import get_user_model

from mwmbl.crawler import dropped_pages
from mwmbl.crawler.dropped_pages import KEPT_DAYS, DroppedPagesDay, read_dropped_pages, record_dropped_pages
from mwmbl.crawler.stats import StatsManager
from mwmbl.models import ApiKey, generate_api_key
from mwmbl.utils import utc_today

User = get_user_model()

RESULTS_URL = "/api/v1/crawler/results"
PAGE_URL = "/admin/dropped-pages/"
TODAY = date(2026, 12, 12)


@pytest.fixture
def redis(monkeypatch):
    client = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(dropped_pages, "get_redis", lambda: client)
    return client


@pytest.fixture
def crawl_key(db):
    user = User.objects.create_user(username="alice", password="test-password")
    raw_key, key_hash = generate_api_key()
    ApiKey.objects.create(user=user, key=key_hash, name="Crawl key", scopes=[ApiKey.Scope.CRAWL])
    return raw_key


def _post_results(client, crawl_key, **fields):
    payload = {"results": [{"url": "https://example.com/a", "title": "t", "extract": "e"}]} | fields
    with (
        patch("mwmbl.crawler.app.index_documents"),
        patch("mwmbl.crawler.app.upload_object", return_value="fake/path.json.gz"),
        patch("mwmbl.crawler.app.stats_manager", StatsManager(fakeredis.FakeRedis(decode_responses=True))),
        patch("mwmbl.crawler.app.record_agreements"),
        patch("mwmbl.crawler.worst_agreements.record_worst_agreements"),
        patch("mwmbl.crawler.app.utc_today", return_value=TODAY),
    ):
        return client.post(RESULTS_URL, content_type="application/json", data=payload, HTTP_X_API_KEY=crawl_key)


def test_a_day_sums_pages_and_counts_each_user_once(redis):
    record_dropped_pages(redis, 1, 30, TODAY)
    record_dropped_pages(redis, 1, 20, TODAY)
    record_dropped_pages(redis, 2, 5, TODAY)
    record_dropped_pages(redis, 3, 7, TODAY - timedelta(days=2))

    days = read_dropped_pages(redis, TODAY)

    assert len(days) == KEPT_DAYS
    assert days[0] == DroppedPagesDay(TODAY, users=2, pages=55)
    assert days[1] == DroppedPagesDay(TODAY - timedelta(days=1), users=0, pages=0)
    assert days[2] == DroppedPagesDay(TODAY - timedelta(days=2), users=1, pages=7)


def test_submitted_results_record_the_pages_dropped(client, redis, crawl_key):
    response = _post_results(client, crawl_key, dropped_pages=12)

    assert response.status_code == 200
    assert read_dropped_pages(redis, TODAY)[0] == DroppedPagesDay(TODAY, users=1, pages=12)


def test_a_submission_without_dropped_pages_records_nothing(client, redis, crawl_key):
    response = _post_results(client, crawl_key)

    assert response.status_code == 200
    assert redis.keys() == []


@pytest.mark.parametrize("dropped", [-1, 1_000_000_001])
def test_out_of_range_counts_are_rejected(client, redis, crawl_key, dropped):
    response = _post_results(client, crawl_key, dropped_pages=dropped)

    assert response.status_code == 422
    assert redis.keys() == []


def test_non_staff_are_redirected_to_login(client, db):
    response = client.get(PAGE_URL)

    assert response.status_code == 302
    assert "/admin/login/" in response.url


def test_staff_see_each_day(client, redis, db):
    staff = User.objects.create_user(username="staff_member_1", password="correctpassword", is_staff=True)
    client.force_login(staff)
    record_dropped_pages(redis, 1, 1234, utc_today())

    response = client.get(PAGE_URL)

    assert response.status_code == 200
    assert response.context["days"][0].pages == 1234
    assert b"1,234" in response.content
