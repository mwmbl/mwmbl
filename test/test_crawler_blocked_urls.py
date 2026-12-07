"""Crawlers fetch the blocks in force as hashes they can look a URL up in, but not read the URLs from."""

import pytest
from django.core.cache import cache
from django.test import Client

from mwmbl.blocked_urls import url_hash_input
from mwmbl.indexer.blacklist_snapshot import hash_domain
from mwmbl.models import BlockedUrl

ENDPOINT = "/api/v1/crawler/blocked-urls"


@pytest.fixture(autouse=True)
def database(settings):
    settings.HAS_DATABASE = True
    cache.clear()
    yield
    cache.clear()


def published_hash(url: str) -> str:
    return f"{hash_domain(url_hash_input(url)):016x}"


@pytest.mark.django_db
def test_lists_the_hashes_of_the_blocks_in_force():
    BlockedUrl.objects.create(url="https://example.com/page", reason="abuse")
    BlockedUrl.objects.create(url="https://commons.m.wikimedia.org/wiki/File:cat.jpg", reason="abuse")
    BlockedUrl.objects.create(url="https://example.com/allowed", reason="wrong", overridden=True)

    response = Client().get(ENDPOINT)

    assert response.status_code == 200
    expected = {
        published_hash("https://example.com/page#top"),
        published_hash("https://commons.wikimedia.org/wiki/File:Cat.jpg"),
    }
    assert set(response.json()["hashes"]) == expected


def test_a_hash_is_the_first_half_of_murmur3_x64_128_of_the_prefixed_key():
    # The value a crawler in another language must reproduce for this URL.
    assert published_hash("https://example.com/page") == "81d2145f764d2e43"


@pytest.mark.django_db
def test_repeated_requests_are_served_from_the_cache(django_assert_num_queries):
    Client().get(ENDPOINT)

    with django_assert_num_queries(0):
        Client().get(ENDPOINT)
