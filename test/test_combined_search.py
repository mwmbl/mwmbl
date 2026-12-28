"""Integration tests for the Combined Search endpoint (/api/v2/combined-search/).

The endpoint's own job is auth, quota, fetching Staan while the index is searched, and
handing both to one ranker. The ranking itself belongs to CombinedLTRRanker and is tested there, so these
tests stub the ranker and Staan: what is checked here
is that each source reaches the pool, that provenance survives as far as the wire, that a
provider being down costs recall rather than the request, and that the quota is enforced
atomically.
"""

import json
import logging
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, override_settings
from ninja_jwt.tokens import RefreshToken
from test_image_search import make_image

import mwmbl.tinysearchengine.combined_search as combined_search
from mwmbl import pricing, search_setup
from mwmbl.imagesearch import commons, seed_images
from mwmbl.imagesearch.seed_images import ImageOutcome, ImageSelection, RankedImage
from mwmbl.indexer import index_batches, seed_crawl
from mwmbl.indexer.index import tokenize_document
from mwmbl.indexer.index_batches import IndexedURLs
from mwmbl.membership import MembershipTier, VolunteerTier
from mwmbl.models import ApiKey, Membership, UserBilling, VolunteerMembership, generate_api_key
from mwmbl.quota import (
    _combined_search_api_monthly_key,
    _combined_search_monthly_key,
    _monthly_key,
    get_monthly_combined_search_api_count,
    get_monthly_count,
)
from mwmbl.tinysearchengine.indexer import Document, DocumentSource, DocumentState, TinyIndex
from mwmbl.utils import utc_today
from mwmbl.widgets.lookup import WidgetStub, default_finder

User = get_user_model()

URL = "/api/v2/combined-search/"
USAGE_URL = "/api/v1/platform/combined-search/usage"

INDEX_RESULT = Document("Tokio internals", "https://blog.example.com/tokio", "A crawled page about tokio.")
STAAN_RESULT = Document(
    "Tokio", "https://tokio.rs/", "An asynchronous runtime for Rust.", 6.0, source=DocumentSource.STAAN
)
# There is no Wikipedia fetch, but the index holds Wikipedia pages of its own.
WIKI_INDEX_RESULT = Document(
    "Tokio (software)",
    "https://en.wikipedia.org/wiki/Tokio",
    "A Rust runtime.",
    state=DocumentState.FROM_WIKI,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


class _Retrieval(list):
    """What the stub ranker retrieves: a list of index pages that a seed crawl can also read."""

    @property
    def pages(self):
        return list(self)


@pytest.fixture
def user(db):
    u = User.objects.create_user(username="csuser", email="cs@example.com", password="x")
    EmailAddress.objects.create(user=u, email="cs@example.com", verified=True, primary=True)
    return u


@pytest.fixture
def access_token(user):
    return str(RefreshToken.for_user(user).access_token)


@pytest.fixture
def api_key(user):
    raw, hashed = generate_api_key()
    key = ApiKey.objects.create(user=user, key=hashed, name="cs", scopes=[ApiKey.Scope.SEARCH])
    key.raw_key = raw
    return key


@pytest.fixture
def client(db):
    return Client()


@pytest.fixture
def fresh_quota(user):
    cache.delete(_combined_search_monthly_key(user.id))
    yield
    cache.delete(_combined_search_monthly_key(user.id))


@pytest.fixture
def stub_sources(monkeypatch):
    """Stub Staan and the ranker, recording what the ranker was given.

    The stub ranker returns the pool unchanged, so the response is the pool: that is what
    lets these tests assert on which sources reached it.
    """
    calls = {}

    def configure(staan=(STAAN_RESULT,), index=(INDEX_RESULT,), new_urls=(STAAN_RESULT.url,)):
        def fake_staan(query, *args, **kwargs):
            calls["staan_query"] = query
            if isinstance(staan, Exception):
                raise staan
            return list(staan)

        def fake_retrieve(query):
            calls["retrieve_query"] = query
            return _Retrieval(index)

        def fake_search_retrieved(retrieval, additional_results):
            calls["additional_results"] = additional_results
            return retrieval + list(additional_results)

        def fake_search(query, additional_results):
            calls["calculator_query"] = query
            return list(index)

        def fake_index(documents, path):
            calls["indexed"] = [document.url for document in documents]
            if isinstance(new_urls, Exception):
                raise new_urls
            return IndexedURLs(stored=set(new_urls), new=set(new_urls))

        monkeypatch.setattr(combined_search, "get_staan_results", fake_staan)
        monkeypatch.setattr(combined_search, "index_new_documents", fake_index)
        monkeypatch.setattr(combined_search, "buffer_staan_copies", lambda documents: None)
        # The router closed over the ranker at registration time, so the ranker instance
        # itself is what has to be patched, not the name in search_setup.
        from mwmbl.search_setup import combined_ranker

        monkeypatch.setattr(combined_ranker, "retrieve", fake_retrieve)
        monkeypatch.setattr(combined_ranker, "search_retrieved", fake_search_retrieved)
        monkeypatch.setattr(combined_ranker, "search", fake_search)
        return calls

    return configure


def _get(client, access_token, query="tokio"):
    return client.get(f"{URL}?q={query}", HTTP_AUTHORIZATION=f"Bearer {access_token}")


# ---------------------------------------------------------------------------
# Auth & quota
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_combined_search_requires_auth(client):
    assert client.get(f"{URL}?q=tokio").status_code == 401


@pytest.mark.django_db
def test_combined_search_with_jwt(client, access_token, fresh_quota, stub_sources):
    stub_sources()

    response = _get(client, access_token)

    assert response.status_code == 200
    assert response.json()["query"] == "tokio"


def _get_with_key(client, api_key):
    return client.get(f"{URL}?q=tokio", HTTP_X_API_KEY=api_key.raw_key)


@pytest.mark.django_db
def test_an_api_key_without_a_spend_limit_is_refused(client, api_key, fresh_quota, redis_cache, stub_sources):
    """There is no free allowance for keyed Combined Search, so it needs a spend limit."""
    stub_sources()

    response = _get_with_key(client, api_key)

    assert response.status_code == 402
    assert "spend limit" in response.json()["detail"]
    assert get_monthly_combined_search_api_count(api_key.user.id) == 0


@pytest.mark.django_db
def test_a_keyed_request_is_billed_on_its_own_counter(client, user, api_key, fresh_quota, redis_cache, stub_sources):
    stub_sources()
    UserBilling.objects.create(user=user, max_monthly_spend_cents=1_000)

    body = _get_with_key(client, api_key).json()

    assert body["monthly_usage"] == 1
    assert body["monthly_limit"] == pricing.combined_search_monthly_cap(1_000, 0)
    assert get_monthly_combined_search_api_count(user.id) == 1
    assert cache.get(_combined_search_monthly_key(user.id)) is None
    assert get_monthly_count(user.id) == 0


@pytest.mark.django_db
def test_a_member_using_a_key_is_billed_not_given_the_membership_quota(
    client, user, api_key, fresh_quota, redis_cache, stub_sources
):
    stub_sources()
    _join(user, MembershipTier.CANOPY)

    assert _get_with_key(client, api_key).status_code == 402


@pytest.mark.django_db
def test_a_keyed_request_over_the_spend_limit_is_refused_and_not_counted(
    client, user, api_key, fresh_quota, redis_cache, stub_sources
):
    stub_sources()
    UserBilling.objects.create(user=user, max_monthly_spend_cents=1_000)
    cap = pricing.combined_search_monthly_cap(1_000, 0)
    cache.set(_combined_search_api_monthly_key(user.id), cap, timeout=3600)

    response = _get_with_key(client, api_key)

    assert response.status_code == 429
    assert "spend limit" in response.json()["detail"]
    assert get_monthly_combined_search_api_count(user.id) == cap


@pytest.mark.django_db
def test_standard_search_overage_uses_up_the_shared_spend_limit(
    client, user, api_key, fresh_quota, redis_cache, stub_sources
):
    """$10 buys 2,000 overage requests of standard search; once they are used, nothing is
    left of the spend limit for Combined Search."""
    stub_sources()
    UserBilling.objects.create(user=user, max_monthly_spend_cents=1_000)
    cache.set(_monthly_key(user.id), pricing.FREE_KEYED_MONTHLY_LIMIT + 2_000, timeout=3600)

    assert _get_with_key(client, api_key).status_code == 429


@pytest.mark.django_db
@override_settings(COMBINED_SEARCH_MONTHLY_LIMITS={"free": 10})
def test_the_response_reports_the_quota(client, access_token, fresh_quota, stub_sources):
    stub_sources()

    body = _get(client, access_token).json()

    assert body["monthly_usage"] == 1
    assert body["monthly_limit"] == 10


@pytest.mark.django_db
@override_settings(COMBINED_SEARCH_MONTHLY_LIMITS={"free": 10})
def test_combined_search_quota_enforced(client, user, access_token, fresh_quota, stub_sources):
    stub_sources()
    cache.set(_combined_search_monthly_key(user.id), 10, timeout=3600)

    assert _get(client, access_token).status_code == 429


@pytest.mark.django_db
@override_settings(COMBINED_SEARCH_MONTHLY_LIMITS={"free": 10})
def test_a_rejected_request_refunds_its_increment(client, user, access_token, fresh_quota, stub_sources):
    """The counter is incremented before it is checked, so that concurrent requests cannot
    both pass. A rejected request must give that increment back, or being over the limit
    once would push the counter up forever."""
    stub_sources()
    key = _combined_search_monthly_key(user.id)
    cache.set(key, 10, timeout=3600)

    _get(client, access_token)

    assert cache.get(key) == 10


@pytest.mark.django_db
@override_settings(COMBINED_SEARCH_MONTHLY_LIMITS={"free": 10})
def test_the_quota_counter_is_its_own(client, user, access_token, fresh_quota, stub_sources):
    """Combined Search must not spend the standard-search or Super Search allowance."""
    from mwmbl.quota import get_monthly_super_search_count

    stub_sources()
    _get(client, access_token)

    assert get_monthly_count(user.id) == 0
    assert get_monthly_super_search_count(user.id) == 0


def _join(user, tier):
    Membership.objects.create(user=user, tier=tier, polar_subscription_id=f"sub_{tier}")


@pytest.mark.django_db
def test_a_volunteer_membership_sets_the_limit(client, user, access_token, fresh_quota, stub_sources):
    stub_sources()
    VolunteerMembership.objects.create(user=user, tier=VolunteerTier.POLLINATOR, valid_until=utc_today())
    cache.set(_combined_search_monthly_key(user.id), 299, timeout=3600)

    last_allowed = _get(client, access_token)
    over_the_limit = _get(client, access_token)

    assert last_allowed.status_code == 200
    assert last_allowed.json()["monthly_limit"] == 300
    assert over_the_limit.status_code == 429


@pytest.mark.django_db
@pytest.mark.parametrize(
    "tier, limit",
    [(None, 30), (MembershipTier.SPROUT, 300), (MembershipTier.SAPLING, 1_500), (MembershipTier.CANOPY, 1_500)],
)
def test_the_limit_is_set_by_the_membership_tier(client, user, access_token, fresh_quota, stub_sources, tier, limit):
    stub_sources()
    if tier is not None:
        _join(user, tier)
    key = _combined_search_monthly_key(user.id)

    cache.set(key, limit - 1, timeout=3600)
    last_allowed = _get(client, access_token)
    over_the_limit = _get(client, access_token)

    assert last_allowed.status_code == 200
    assert last_allowed.json()["monthly_limit"] == limit
    assert over_the_limit.status_code == 429


@pytest.mark.django_db
def test_the_usage_endpoint_reports_the_members_quota(client, user, access_token, fresh_quota):
    _join(user, MembershipTier.SAPLING)
    cache.set(_combined_search_monthly_key(user.id), 7, timeout=3600)

    response = client.get(USAGE_URL, HTTP_AUTHORIZATION=f"Bearer {access_token}")

    assert response.status_code == 200
    assert response.json() == {"monthly_usage": 7, "monthly_limit": 1_500}


@pytest.mark.django_db
def test_the_usage_endpoint_reports_the_default_quota_for_a_non_member(client, access_token, fresh_quota):
    response = client.get(USAGE_URL, HTTP_AUTHORIZATION=f"Bearer {access_token}")

    assert response.json() == {"monthly_usage": 0, "monthly_limit": 30}


@pytest.mark.django_db
def test_the_usage_endpoint_requires_a_jwt(client):
    assert client.get(USAGE_URL).status_code == 401


# ---------------------------------------------------------------------------
# The pool
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_both_sources_reach_the_response(client, access_token, fresh_quota, stub_sources):
    stub_sources()

    results = _get(client, access_token).json()["results"]

    assert [result["url"] for result in results] == [INDEX_RESULT.url, STAAN_RESULT.url]


@pytest.mark.django_db
def test_each_result_names_the_provider_it_came_from(client, access_token, fresh_quota, stub_sources):
    stub_sources(index=(INDEX_RESULT, WIKI_INDEX_RESULT))

    results = _get(client, access_token).json()["results"]

    assert [result["engine"] for result in results] == ["mwmbl", "wikipedia", "eusp"]


@pytest.mark.django_db
def test_the_external_results_are_passed_in_as_additional_results(client, access_token, fresh_quota, stub_sources):
    """Staan goes in through Ranker.get_results' additional_results hook, which is what gets
    it blacklist-filtered and ranked alongside the index candidates."""
    calls = stub_sources()

    _get(client, access_token)

    assert [document.url for document in calls["additional_results"]] == [STAAN_RESULT.url]


@pytest.mark.django_db
def test_the_index_is_searched_while_staan_is_in_flight(client, access_token, fresh_quota, stub_sources, monkeypatch):
    """Staan is the slow call, so the index lookup must overlap it, not wait for it. Each
    stub waits for the other to start: run one after the other, the first would time out."""
    stub_sources()
    staan_started = threading.Event()
    retrieve_started = threading.Event()
    from mwmbl.search_setup import combined_ranker

    fake_retrieve = combined_ranker.retrieve
    fake_staan = combined_search.get_staan_results

    def overlapping_retrieve(query):
        retrieve_started.set()
        assert staan_started.wait(timeout=5)
        return fake_retrieve(query)

    def overlapping_staan(query, *args, **kwargs):
        staan_started.set()
        assert retrieve_started.wait(timeout=5)
        return fake_staan(query, *args, **kwargs)

    monkeypatch.setattr(combined_ranker, "retrieve", overlapping_retrieve)
    monkeypatch.setattr(combined_search, "get_staan_results", overlapping_staan)

    results = _get(client, access_token).json()["results"]

    assert [result["url"] for result in results] == [INDEX_RESULT.url, STAAN_RESULT.url]


@pytest.mark.django_db
def test_the_query_reaches_staan(client, access_token, fresh_quota, stub_sources):
    calls = stub_sources()

    _get(client, access_token, query="rust")

    assert calls["staan_query"] == "rust"
    assert calls["retrieve_query"] == "rust"


@pytest.mark.django_db
def test_the_result_count_matches_the_results(client, access_token, fresh_quota, stub_sources):
    stub_sources()

    body = _get(client, access_token).json()

    assert body["number_of_results"] == len(body["results"])


# ---------------------------------------------------------------------------
# Degradation
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_staan_returning_nothing_still_serves_the_index(client, access_token, fresh_quota, stub_sources):
    stub_sources(staan=())

    results = _get(client, access_token).json()["results"]

    assert [result["url"] for result in results] == [INDEX_RESULT.url]


@pytest.mark.django_db
def test_an_empty_pool_is_an_empty_response_not_an_error(client, access_token, fresh_quota, stub_sources):
    stub_sources(staan=(), index=())

    body = _get(client, access_token).json()

    assert body["results"] == []
    assert body["number_of_results"] == 0


# ---------------------------------------------------------------------------
# Indexing Staan's results
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_staan_results_are_indexed_as_crawled_pages(client, access_token, fresh_quota, stub_sources):
    calls = stub_sources(new_urls=("https://a.example/", "https://b.example/", "https://c.example/"))

    body = _get(client, access_token, query="rust").json()

    assert calls["indexed"] == [STAAN_RESULT.url]
    assert body["pages_indexed"] == 3


@pytest.mark.django_db
def test_nothing_from_staan_indexes_nothing(client, access_token, fresh_quota, stub_sources):
    calls = stub_sources(staan=())

    body = _get(client, access_token).json()

    assert "indexed" not in calls
    assert body["pages_indexed"] == 0


@pytest.mark.django_db
def test_a_failed_index_write_still_serves_the_results(client, access_token, fresh_quota, stub_sources):
    stub_sources(new_urls=OSError("disk full"))

    body = _get(client, access_token).json()

    assert body["pages_indexed"] == 0
    assert [result["url"] for result in body["results"]] == [INDEX_RESULT.url, STAAN_RESULT.url]


@pytest.fixture
def staan_index_path(tmp_path, monkeypatch, redis_cache):
    index_path = Path(tmp_path) / "index.tinysearch"
    with TinyIndex.create(Document, str(index_path), num_pages=64, page_size=4096):
        pass
    monkeypatch.setattr(combined_search, "index_path", index_path)
    monkeypatch.setattr(index_batches, "filter_blacklisted_documents", lambda documents: documents)
    return str(index_path)


def test_index_staan_results_writes_new_pages_once(staan_index_path):
    assert combined_search.index_staan_results([STAAN_RESULT]) == {STAAN_RESULT.url}
    assert combined_search.index_staan_results([STAAN_RESULT]) == set()

    with TinyIndex(Document, staan_index_path, "r") as index:
        assert [document.url for document in index.retrieve("tokio")] == [STAAN_RESULT.url]


def test_index_staan_results_files_them_under_their_own_terms_alone(staan_index_path):
    """As a crawled page is, so that what a search wrote does not say what was searched for."""
    combined_search.index_staan_results([STAAN_RESULT])

    with TinyIndex(Document, staan_index_path, "r") as index:
        terms = {document.term for page in range(64) for document in index.get_page(page)}
    tokens = tokenize_document(STAAN_RESULT.url, STAAN_RESULT.title, STAAN_RESULT.extract, None).tokens
    assert terms and terms <= set(tokens)


def test_index_staan_results_marks_them_as_staans_in_the_index(staan_index_path):
    """Not as STAAN, which the rankers read as a result of this request with Staan's rank in
    its score, and not as nothing, which would pass them off as our own crawl."""
    combined_search.index_staan_results([STAAN_RESULT])

    with TinyIndex(Document, staan_index_path, "r") as index:
        assert [(document.source, document.score) for document in index.retrieve("tokio")] == [
            (DocumentSource.STAAN_INDEXED, None)
        ]


# ---------------------------------------------------------------------------
# Seed crawls (the crawl itself is tested in test_seed_crawl.py)
# ---------------------------------------------------------------------------

NEW_PAGES_URL = f"{URL}new-pages"


@pytest.fixture
def crawl_sources(stub_sources, monkeypatch):
    monkeypatch.setattr(seed_crawl, "find_blacklisted_urls", lambda documents: set())
    return stub_sources


def _crawl(client, access_token, query="tokio"):
    return client.get(f"{URL}?q={query}&crawl=true", HTTP_AUTHORIZATION=f"Bearer {access_token}")


@pytest.mark.django_db
def test_crawl_schedules_a_seed_crawl_of_what_the_index_lacked(
    client, user, access_token, fresh_quota, redis_cache, crawl_sources
):
    crawl_sources()

    body = _crawl(client, access_token).json()

    assert body["crawl_scheduled"] is True
    assert body["crawl_outcome"] == "scheduled"
    assert body["crawls_ahead"] == 0
    record_key = seed_crawl._record_key(user.id, "tokio")
    assert redis_cache.zrange(seed_crawl.READY_KEY, 0, -1) == [record_key.encode()]
    record = {key.decode(): value.decode() for key, value in redis_cache.hgetall(record_key).items()}
    assert seed_crawl.Frontier.from_json(record["frontier"]).queues == {"tokio.rs": [STAAN_RESULT.url]}
    assert json.loads(record["new_seed_urls"]) == [STAAN_RESULT.url]
    assert json.loads(record["domains"]) == {"tokio.rs": 1}
    assert seed_crawl.get_seed_crawl(user.id, "tokio")["status"] == "queued"


@pytest.mark.django_db
def test_a_seed_search_counts_itself_in_the_users_total(
    client, user, access_token, fresh_quota, redis_cache, crawl_sources
):
    crawl_sources()

    _crawl(client, access_token)
    user.refresh_from_db()

    assert user.seed_searches == 1


@pytest.mark.django_db
def test_a_seed_search_that_cannot_start_a_crawl_is_not_counted(
    client, user, access_token, fresh_quota, redis_cache, crawl_sources
):
    crawl_sources()
    _crawl(client, access_token, query="tokio")

    body = _crawl(client, access_token, query="tokio").json()
    user.refresh_from_db()

    assert body["crawl_outcome"] == "already_running"
    assert user.seed_searches == 1


@pytest.mark.django_db
def test_a_search_without_the_crawl_flag_is_not_counted(client, user, access_token, fresh_quota, stub_sources):
    stub_sources(new_urls=("https://a.example/",))

    _get(client, access_token)
    user.refresh_from_db()

    assert user.seed_searches == 0


@pytest.mark.django_db
def test_no_crawl_without_the_flag(client, access_token, fresh_quota, redis_cache, crawl_sources):
    crawl_sources()

    body = _get(client, access_token).json()

    assert body["crawl_scheduled"] is False
    assert body["crawl_outcome"] is None
    assert redis_cache.zcard(seed_crawl.READY_KEY) == 0


@pytest.mark.django_db
def test_no_crawl_when_the_index_already_has_every_staan_result(
    client, access_token, fresh_quota, redis_cache, crawl_sources
):
    crawl_sources(index=(INDEX_RESULT, STAAN_RESULT))

    body = _crawl(client, access_token).json()

    assert body["crawl_scheduled"] is False
    assert body["crawl_outcome"] == "already_indexed"
    assert redis_cache.zcard(seed_crawl.READY_KEY) == 0


@pytest.mark.django_db
def test_a_second_crawl_is_queued_behind_the_first(client, access_token, fresh_quota, redis_cache, crawl_sources):
    crawl_sources()
    _crawl(client, access_token, query="tokio")

    body = _crawl(client, access_token, query="rust").json()

    assert body["crawl_scheduled"] is True
    assert body["crawl_outcome"] == "scheduled"
    assert body["crawls_ahead"] == 1
    assert body["active_crawl_queries"] is None


@pytest.mark.django_db
def test_a_crawl_skipped_for_too_many_names_those_queued(
    client, access_token, fresh_quota, redis_cache, crawl_sources, settings
):
    settings.SEED_CRAWL_MAX_PER_USER = 2
    crawl_sources()
    _crawl(client, access_token, query="tokio")
    _crawl(client, access_token, query="rust")

    body = _crawl(client, access_token, query="async").json()

    assert body["crawl_scheduled"] is False
    assert body["crawl_outcome"] == "too_many_crawls"
    assert body["crawls_ahead"] is None
    assert body["active_crawl_queries"] == ["tokio", "rust"]


@pytest.mark.django_db
def test_crawl_is_refused_with_an_api_key_and_not_counted(
    client, user, api_key, fresh_quota, redis_cache, crawl_sources
):
    crawl_sources()
    UserBilling.objects.create(user=user, max_monthly_spend_cents=1_000)

    response = client.get(f"{URL}?q=tokio&crawl=true", HTTP_X_API_KEY=api_key.raw_key)

    assert response.status_code == 403
    assert get_monthly_combined_search_api_count(user.id) == 0


@pytest.mark.django_db
def test_new_pages_reports_the_crawl_for_the_query(client, access_token, fresh_quota, redis_cache, crawl_sources):
    crawl_sources()
    _crawl(client, access_token)

    response = client.get(f"{NEW_PAGES_URL}?q=tokio", HTTP_AUTHORIZATION=f"Bearer {access_token}")

    assert response.status_code == 200
    assert response.json()["status"] == "queued"
    assert response.json()["pages"] == []


@pytest.mark.django_db
def test_new_pages_is_404_without_a_crawl(client, access_token, redis_cache):
    response = client.get(f"{NEW_PAGES_URL}?q=tokio", HTTP_AUTHORIZATION=f"Bearer {access_token}")

    assert response.status_code == 404


@pytest.mark.django_db
def test_new_pages_only_shows_the_users_own_crawls(client, access_token, fresh_quota, redis_cache, crawl_sources):
    crawl_sources()
    _crawl(client, access_token)
    other = User.objects.create_user(username="other", email="other@example.com", password="x")
    other_token = str(RefreshToken.for_user(other).access_token)

    response = client.get(f"{NEW_PAGES_URL}?q=tokio", HTTP_AUTHORIZATION=f"Bearer {other_token}")

    assert response.status_code == 404


@pytest.mark.django_db
def test_new_pages_requires_a_jwt(client, api_key):
    assert client.get(f"{NEW_PAGES_URL}?q=tokio", HTTP_X_API_KEY=api_key.raw_key).status_code == 401


@pytest.mark.django_db
def test_new_pages_count_reports_how_many_pages_the_crawl_added(
    client, user, access_token, fresh_quota, redis_cache, crawl_sources
):
    crawl_sources()
    _crawl(client, access_token)
    redis_cache.rpush(f"{seed_crawl._record_key(user.id, 'tokio')}:pages", '{"url": "u", "title": "t", "extract": ""}')

    response = client.get(f"{NEW_PAGES_URL}/count?q=tokio", HTTP_AUTHORIZATION=f"Bearer {access_token}")

    assert response.status_code == 200
    assert response.json()["pages_indexed"] == 1
    assert response.json()["status"] == "queued"
    assert "pages" not in response.json()


@pytest.mark.django_db
def test_new_pages_count_is_404_without_a_crawl(client, access_token, redis_cache):
    response = client.get(f"{NEW_PAGES_URL}/count?q=tokio", HTTP_AUTHORIZATION=f"Bearer {access_token}")

    assert response.status_code == 404


@pytest.mark.django_db
def test_new_pages_count_requires_a_jwt(client, api_key):
    assert client.get(f"{NEW_PAGES_URL}/count?q=tokio", HTTP_X_API_KEY=api_key.raw_key).status_code == 401


# ---------------------------------------------------------------------------
# Images (images=true)
# ---------------------------------------------------------------------------

PANDA = make_image("Red panda.jpg", page_url="https://commons.wikimedia.org/wiki/File:Red_panda_%C3%A9.jpg")
PANDA_ZOO = make_image("Red panda zoo.jpg", page_url="https://commons.wikimedia.org/wiki/File:Red_panda_zoo.jpg")
# The strip's first image as a web result, written as a crawled link might be.
PANDA_WEB_RESULT = Document("Red panda", "https://commons.m.wikimedia.org/wiki/File:Red panda é.jpg", "A file.")


@pytest.fixture
def stub_images(monkeypatch, settings):
    """Stub both phases of seed_images. finish records what it was given and returns `state.selection`."""
    settings.IMAGE_SEARCH_ENABLED = True
    state = SimpleNamespace(
        selection=ImageSelection(ImageOutcome.SHOWN, [RankedImage(PANDA, 2.9), RankedImage(PANDA_ZOO, 1.7)]),
        started=[],
        finish_args=None,
        ranking_done_when_finish_began=None,
    )

    def fake_start(query):
        state.started.append(query)
        return "search"

    async def fake_finish(search, staan_results, web_ranking):
        state.ranking_done_when_finish_began = web_ranking.done()
        state.finish_args = (search, staan_results)
        await web_ranking
        return state.selection

    monkeypatch.setattr(seed_images, "start", fake_start)
    monkeypatch.setattr(seed_images, "finish", fake_finish)
    return state


def _images(client, access_token, query="red panda"):
    return client.get(f"{URL}?q={query}&images=true", HTTP_AUTHORIZATION=f"Bearer {access_token}")


@pytest.mark.django_db
def test_without_the_flag_there_is_no_image_search(client, access_token, fresh_quota, stub_sources, stub_images):
    stub_sources()

    body = _get(client, access_token).json()

    assert body["image_outcome"] is None
    assert body["images"] == []
    assert body["images_display_count"] == 4
    assert stub_images.started == []


@pytest.mark.django_db
def test_images_are_returned_best_first_in_the_shared_format(
    client, access_token, fresh_quota, stub_sources, stub_images
):
    stub_sources()

    body = _images(client, access_token).json()

    assert body["image_outcome"] == "shown"
    assert body["images"][0] == {
        "title": "Red panda.jpg",
        "page_url": PANDA.page_url,
        "thumbnail_url": PANDA.thumbnail_url,
        "source": "commons",
        "license_name": "CC BY-SA 4.0",
        "license_url": "https://creativecommons.org/licenses/by-sa/4.0",
    }
    assert [image["title"] for image in body["images"]] == ["Red panda.jpg", "Red panda zoo.jpg"]
    assert stub_images.started == ["red panda"]
    assert stub_images.finish_args == ("search", [STAAN_RESULT])


@pytest.mark.django_db
def test_images_are_finished_alongside_web_ranking(
    client, access_token, fresh_quota, stub_sources, stub_images, monkeypatch
):
    """finish is handed web ranking while it is still running, so that the image requests overlap it."""
    stub_sources()
    from mwmbl.search_setup import combined_ranker

    fake_search_retrieved = combined_ranker.search_retrieved

    def slow_search_retrieved(retrieval, additional_results):
        time.sleep(0.2)
        return fake_search_retrieved(retrieval, additional_results)

    monkeypatch.setattr(combined_ranker, "search_retrieved", slow_search_retrieved)

    assert _images(client, access_token).status_code == 200
    assert stub_images.ranking_done_when_finish_began is False


@pytest.mark.django_db
def test_images_in_the_strip_are_left_out_of_the_web_results(
    client, access_token, fresh_quota, stub_sources, stub_images
):
    stub_sources(index=(INDEX_RESULT, PANDA_WEB_RESULT))

    body = _images(client, access_token).json()

    assert [result["url"] for result in body["results"]] == [INDEX_RESULT.url, STAAN_RESULT.url]
    assert body["number_of_results"] == 2


@pytest.mark.django_db
def test_web_results_are_kept_when_no_images_are_shown(client, access_token, fresh_quota, stub_sources, stub_images):
    stub_images.selection = ImageSelection(ImageOutcome.NOT_NEEDED, [])
    stub_sources(index=(INDEX_RESULT, PANDA_WEB_RESULT))

    body = _images(client, access_token).json()

    assert body["image_outcome"] == "not_needed"
    assert body["images"] == []
    assert len(body["results"]) == 3


@pytest.mark.django_db
def test_images_a_query_needs_lead_the_page(client, access_token, fresh_quota, stub_sources, stub_images):
    stub_sources(index=(INDEX_RESULT, PANDA_WEB_RESULT))

    assert _images(client, access_token).json()["images_position"] == 0


@pytest.mark.django_db
def test_images_a_query_doesnt_need_are_shown_further_down(
    client, access_token, fresh_quota, stub_sources, stub_images, settings
):
    settings.IMAGES_LOW_NEED_POSITION = 1
    stub_images.selection = ImageSelection(ImageOutcome.NOT_NEEDED, [RankedImage(PANDA, 2.9)])
    stub_sources(index=(INDEX_RESULT,))

    body = _images(client, access_token).json()

    assert body["image_outcome"] == "not_needed"
    assert [image["title"] for image in body["images"]] == ["Red panda.jpg"]
    assert body["images_position"] == 1


@pytest.mark.django_db
def test_a_low_need_strip_is_never_placed_past_the_last_result(
    client, access_token, fresh_quota, stub_sources, stub_images, settings
):
    settings.IMAGES_LOW_NEED_POSITION = 10
    stub_images.selection = ImageSelection(ImageOutcome.NOT_NEEDED, [RankedImage(PANDA, 2.9)])
    stub_sources(index=(INDEX_RESULT,))

    body = _images(client, access_token).json()

    assert body["images_position"] == len(body["results"])


@pytest.mark.django_db
def test_switched_off_images_are_unavailable_without_asking_commons(
    client, access_token, fresh_quota, stub_sources, stub_images, settings, monkeypatch
):
    settings.IMAGE_SEARCH_ENABLED = False
    commons_searches = []
    monkeypatch.setattr(commons, "search_commons", lambda *args: commons_searches.append(args))
    stub_sources()

    body = _images(client, access_token).json()

    assert body["image_outcome"] == "unavailable"
    assert body["images"] == []
    assert stub_images.started == []
    assert commons_searches == []


@pytest.mark.django_db
def test_images_work_with_an_api_key(client, user, api_key, fresh_quota, redis_cache, stub_sources, stub_images):
    stub_sources()
    UserBilling.objects.create(user=user, max_monthly_spend_cents=1_000)

    response = client.get(f"{URL}?q=tokio&images=true", HTTP_X_API_KEY=api_key.raw_key)

    assert response.status_code == 200
    assert response.json()["image_outcome"] == "shown"


@pytest.mark.django_db
def test_the_image_log_has_the_outcome_but_not_the_query_or_the_images(
    client, access_token, fresh_quota, stub_sources, stub_images, caplog
):
    stub_sources()

    # At the root, so that a line from any logger that held the query would be caught.
    with caplog.at_level(logging.INFO):
        _images(client, access_token, query="unusual-query")

    image_lines = [record.getMessage() for record in caplog.records if record.getMessage().startswith("Images")]
    assert len(image_lines) == 1
    assert image_lines[0].startswith("Images shown: 2 in ")
    assert "unusual-query" not in caplog.text
    assert "Red panda" not in caplog.text
    assert PANDA.sha1 not in caplog.text


def _indexed_file(name: str, source=DocumentSource.COMMONS_CC_BY_4_0) -> Document:
    return Document(name, f"https://commons.wikimedia.org/wiki/File:{name}.jpg", "A file.", source=source)


@pytest.mark.django_db
def test_indexed_commons_files_fill_the_strip_after_seed_images_and_leave_the_web_results(
    client, access_token, fresh_quota, stub_sources, stub_images
):
    tower = _indexed_file("Tower")
    stub_sources(index=(INDEX_RESULT, tower))

    body = _images(client, access_token).json()

    assert [image["title"] for image in body["images"]] == ["Red panda.jpg", "Red panda zoo.jpg", "Tower.jpg"]
    assert tower.url not in [result["url"] for result in body["results"]]


@pytest.mark.django_db
def test_an_indexed_file_the_seed_strip_has_is_not_shown_twice(
    client, access_token, fresh_quota, stub_sources, stub_images
):
    panda = Document(
        "Panda", "https://commons.wikimedia.org/wiki/File:Red_panda_%C3%A9.jpg", "x", source=DocumentSource.COMMONS_CC0
    )
    stub_sources(index=(panda,))

    body = _images(client, access_token).json()

    assert [image["title"] for image in body["images"]] == ["Red panda.jpg", "Red panda zoo.jpg"]
    assert [result["url"] for result in body["results"]] == [STAAN_RESULT.url]


# ---------------------------------------------------------------------------
# Widgets
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_widgets_the_query_triggers_are_in_the_response(client, access_token, fresh_quota, stub_sources, monkeypatch):
    calls = stub_sources()
    stub = WidgetStub(title="York weather, UK", url="https://example.com/york", source_name="Example Weather")
    found = {}

    def fake_find(query, tiny_index):
        found["query"] = query
        found["tiny_index"] = tiny_index
        return [stub]

    # As with the ranker, the router closed over the finder at registration time.
    monkeypatch.setattr(default_finder(), "find", fake_find)

    body = _get(client, access_token, query="weather in york").json()

    assert body["widgets"] == [stub.dict()]
    assert found == {"query": "weather in york", "tiny_index": search_setup.tiny_index}
    assert calls["staan_query"] == "weather in york"


@pytest.mark.django_db
def test_a_query_without_a_trigger_word_has_no_widgets(client, access_token, fresh_quota, stub_sources):
    stub_sources()

    assert _get(client, access_token, query="rust").json()["widgets"] == []


@pytest.mark.django_db
def test_arithmetic_is_answered_from_the_calculator_results_alone(client, access_token, fresh_quota, stub_sources):
    calls = stub_sources()

    response = client.get(
        URL + "?" + urlencode({"q": " 164*8 ", "crawl": "true", "images": "true"}),
        HTTP_AUTHORIZATION=f"Bearer {access_token}",
    )
    body = response.json()

    assert body["widgets"] == [{"type": "calculation", "expression": "164*8", "result": "1312"}]
    assert body["query"] == " 164*8 "
    assert body["monthly_usage"] == 1
    assert [result["url"] for result in body["results"]] == [INDEX_RESULT.url]
    assert body["crawl_outcome"] is None
    assert body["image_outcome"] is None
    assert body["pages_indexed"] == 0
    assert calls == {"calculator_query": "calculator"}
