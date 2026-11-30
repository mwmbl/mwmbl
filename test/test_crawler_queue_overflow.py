"""Crawlers report the pages they drop from a full submission queue, and admins see it per day (#709)."""

from datetime import timedelta

import fakeredis
import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from mwmbl import traffic
from mwmbl.crawler import queue_overflow
from mwmbl.crawler.batch import MAX_DROPPED_PER_REPORT
from mwmbl.models import ApiKey, generate_api_key
from mwmbl.utils import utc_today

User = get_user_model()

REPORT_URL = "/api/v1/crawler/queue-overflow"
PAGE_URL = "/admin/crawler-queue-overflow/"


@pytest.fixture
def redis(monkeypatch):
    client = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(traffic, "get_redis", lambda: client)
    return client


def make_crawler(username, scope=ApiKey.Scope.CRAWL):
    user = User.objects.create_user(username=username, email=f"{username}@example.com", password="pass")
    raw_key, key_hash = generate_api_key()
    ApiKey.objects.create(user=user, key=key_hash, name="Test key", scopes=[scope])
    return user, raw_key


def post_report(raw_key, device_name="crawler-1", dropped=50):
    report = {"device_name": device_name, "crawler_version": "2.0.13", "dropped": dropped}
    return Client().post(REPORT_URL, content_type="application/json", data=report, HTTP_X_API_KEY=raw_key)


@pytest.mark.django_db
def test_reports_are_summed_per_user_and_devices_counted(redis):
    alice, alice_key = make_crawler("alice")
    bob, bob_key = make_crawler("bob")

    post_report(alice_key, "laptop", 50)
    post_report(alice_key, "laptop", 30)
    post_report(alice_key, "server", 20)
    response = post_report(bob_key, "laptop", 5)

    assert response.status_code == 200
    today = utc_today()
    overflow = queue_overflow.read_queue_overflow(redis, [today])[today]
    assert overflow == {"dropped_by_user": {alice.id: 100, bob.id: 5}, "devices": 3}


@pytest.mark.django_db
def test_a_report_needs_a_crawl_key(redis):
    _, search_key = make_crawler("searcher", scope=ApiKey.Scope.SEARCH)

    response = post_report(search_key)

    assert response.status_code == 401
    assert redis.keys() == []


@pytest.mark.django_db
@pytest.mark.parametrize("dropped", [0, MAX_DROPPED_PER_REPORT + 1])
def test_a_report_must_drop_a_bounded_number_of_pages(redis, dropped):
    _, raw_key = make_crawler("alice")

    response = post_report(raw_key, dropped=dropped)

    assert response.status_code == 422
    assert redis.keys() == []


@pytest.fixture
def staff_client(client, db):
    user = User.objects.create_user(username="staff_member_1", password="correctpassword", is_staff=True)
    client.force_login(user)
    return client


def test_non_staff_are_redirected_to_login(client, db):
    response = client.get(PAGE_URL)

    assert response.status_code == 302
    assert "/admin/login/" in response.url


def test_the_page_charts_users_per_day_and_ranks_users_by_pages_dropped(staff_client, redis):
    alice, _ = make_crawler("alice")
    bob, _ = make_crawler("bob")
    today = utc_today()
    yesterday = today - timedelta(days=1)
    queue_overflow.record_queue_overflow(redis, today, alice.id, "laptop", 10)
    queue_overflow.record_queue_overflow(redis, today, bob.id, "laptop", 40)
    queue_overflow.record_queue_overflow(redis, yesterday, alice.id, "laptop", 60)

    response = staff_client.get(PAGE_URL, {"days": 7})

    assert response.status_code == 200
    bars = response.context["chart"]["bars"]
    assert len(bars) == 7
    assert [(bar["users"], bar["dropped"], bar["height_px"]) for bar in bars[-2:]] == [(1, 60, 110), (2, 50, 220)]
    assert bars[0]["height_px"] == 0
    assert [(user["username"], user["dropped"]) for user in response.context["top_users"]] == [
        ("alice", 70),
        ("bob", 40),
    ]
    assert "Crawler queue overflow" in staff_client.get("/admin/").content.decode()
