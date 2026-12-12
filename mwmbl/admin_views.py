"""Admin-only status pages: the blacklist filtering state in Redis, the weekly index count,
the search traffic counters, paying users, and crawlers dropping pages from a full queue.

Blacklist status: retrieval filtering, the snapshot refresh and the index purge are three
processes talking to each other through Redis keys, and none of that state is reachable
from the Django admin: a snapshot that never publishes and a purge queue that never drains
look exactly like everything working, because retrieval quietly falls back to the built-in
rules either way. This puts the whole loop - the published snapshot, what this worker
actually loaded, the queue waiting to be purged, and the background tasks that maintain
both - on one page.

The page is read-only, and deliberately cheap: the snapshot's size comes from STRLEN so a
page load never pulls the ~11 MB blob out of Redis, and the queue is sampled with
SRANDMEMBER so looking at it cannot consume it.

Search traffic: #425 counts every search request into Redis, and being read is the whole of
what those counters are for - #411 asks how many searches a day, how much of that is one
client at volume, and how much of it is our own server-side render. The page describes rather
than judges, for the same reason the classification stayed out of the keys: any rule about
what a bot looks like belongs to whoever is reading, and can be a different rule next week.
"""

import os
from collections import Counter, defaultdict
from datetime import date, timedelta
from logging import getLogger

from background_task.models import CompletedTask, Task
from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.core.cache import cache
from django.db.models import F, OuterRef, Q, Subquery
from django.http import HttpRequest, HttpResponseBadRequest
from django.shortcuts import render
from redis import RedisError

from mwmbl import count_urls, pricing, provider_usage, quota, search_callers, search_setup, traffic
from mwmbl.crawler import queue_overflow, worst_agreements
from mwmbl.crawler.stats import BLACKLISTED_REMOVED_COUNT_KEY
from mwmbl.curated_domains import get_curated_domains
from mwmbl.indexer import blacklist_snapshot, purge_queue
from mwmbl.indexer.blacklist_snapshot import (
    HASH_DTYPE,
    SNAPSHOT_KEY,
    SNAPSHOT_VERSION_KEY,
    get_snapshot_blacklist,
)
from mwmbl.indexer.purge_queue import MAX_QUEUE_SIZE, PURGE_QUEUE_KEY, peek_purge_queue
from mwmbl.membership import TIERS, VOLUNTEER_TIERS, combined_search_monthly_limit
from mwmbl.models import ApiKey, Membership, MwmblUser
from mwmbl.traffic import (
    HEADER_LABELS,
    STATUS_LABELS,
    TRACKED_USER_AGENTS,
    TRAFFIC_EXPIRE_SECONDS,
    USER_AGENT_EXPIRE_SECONDS,
    read_request_counts,
    read_user_agent_counts,
)
from mwmbl.utils import utc_today
from mwmbl.volunteer_membership import current_volunteer_memberships

logger = getLogger(__name__)


SNAPSHOT_TASK_NAME = "mwmbl.background.refresh_blacklist_snapshot"
PURGE_TASK_NAME = "mwmbl.background.purge_blacklisted_from_queue"
INDEX_COUNT_TASK_NAME = "mwmbl.background.count_index_urls"

SECONDS_PER_DAY = 60 * 60 * 24

QUEUE_SAMPLE_SIZE = 50
REMOVED_COUNT_DAYS = 14
# As far back as published counts are kept.
PUBLISHED_INDEX_COUNT_DAYS = count_urls.LONG_EXPIRE_SECONDS // SECONDS_PER_DAY


def _snapshot_status() -> dict:
    """What is published, and what this worker is actually filtering against.

    The two can differ, and the difference is the interesting part. Each gunicorn worker
    loads the snapshot independently and only re-checks every
    BLACKLIST_SNAPSHOT_CHECK_SECONDS, so a freshly published snapshot legitimately shows
    as out of date here for a few minutes. A worker stuck on an old version for longer
    than that is a real problem.
    """
    client = blacklist_snapshot.get_redis()
    published_version = client.get(SNAPSHOT_VERSION_KEY)
    if published_version is not None:
        published_version = published_version.decode()

    # STRLEN, not GET: the blob is ~11 MB and this page is only reporting on its size.
    # Missing keys have length 0, which is also how the blob's absence is detected.
    blob_size = client.strlen(SNAPSHOT_KEY)

    snapshot = get_snapshot_blacklist()
    return {
        "published_version": published_version,
        "blob_present": blob_size > 0,
        "blob_size": blob_size,
        "blob_domains": blob_size // HASH_DTYPE.itemsize,
        # load_now() refuses a blob that is not a whole number of hashes, so surface the
        # same check rather than leaving a rejected snapshot looking healthy here.
        "blob_size_valid": blob_size % HASH_DTYPE.itemsize == 0,
        "loaded_version": snapshot.loaded_version,
        "loaded_domains": snapshot.num_domains,
        "up_to_date": snapshot.loaded_version == published_version,
        "check_seconds": settings.BLACKLIST_SNAPSHOT_CHECK_SECONDS,
        "refresh_seconds": settings.BLACKLIST_SNAPSHOT_REFRESH_SECONDS,
    }


def _queue_status() -> dict:
    client = purge_queue.get_redis()
    size = client.scard(PURGE_QUEUE_KEY)
    return {
        "size": size,
        "max_size": MAX_QUEUE_SIZE,
        "full": size >= MAX_QUEUE_SIZE,
        "batch_size": settings.BLACKLIST_PURGE_BATCH_SIZE,
        "interval_seconds": settings.BLACKLIST_PURGE_INTERVAL_SECONDS,
        "sample": peek_purge_queue(QUEUE_SAMPLE_SIZE, client),
    }


def _removed_counts(days: int) -> list[dict]:
    """Documents the purge has removed from the index, per day, most recent first.

    Retrieval filters blacklisted domains out of results whether or not the removal ever
    happens, so a queue that is filling while this stays at zero is the signature of a
    broken loop - see StatsManager.record_blacklisted_removed.
    """
    client = purge_queue.get_redis()
    today = utc_today()
    dates = [today - timedelta(days=i) for i in range(days)]
    counts = client.mget([BLACKLISTED_REMOVED_COUNT_KEY.format(date=date) for date in dates])
    return [{"date": date, "count": int(count) if count else 0} for date, count in zip(dates, counts)]


def _curated_status() -> dict:
    """Approved domains, and whether any of them are still being filtered out.

    Curated domains are subtracted from the remote lists when the snapshot is built, so
    "still blacklisted" is normally zero. Anything listed here is either waiting for the
    next rebuild, or blocked by a local rule curation does not override - EXCLUDED_DOMAINS
    or DOMAIN_BLACKLIST_REGEX - which is otherwise invisible.
    """
    curated_domains = get_curated_domains()
    still_blacklisted = get_snapshot_blacklist().filter_blacklisted(curated_domains)
    return {
        "count": len(curated_domains),
        "still_blacklisted": sorted(still_blacklisted),
        "approval_delay_seconds": settings.BLACKLIST_SNAPSHOT_APPROVAL_DELAY_SECONDS,
    }


def _task_status(task_names: list[str]) -> list[dict]:
    """The background tasks that maintain the state a status page reports on.

    None of them runs without a `manage.py process_tasks` worker, and one running an image
    that predates a task skips it silently by name rather than failing - so "pending,
    run_at long past, never completed" is what a missing or stale worker looks like, and
    it is otherwise invisible.
    """
    pending = {task.task_name: task for task in Task.objects.filter(task_name__in=task_names)}

    statuses = []
    for task_name in task_names:
        last_completed = CompletedTask.objects.filter(task_name=task_name).order_by("-run_at").first()
        statuses.append(
            {
                "name": task_name,
                "task": pending.get(task_name),
                "last_completed": last_completed,
            }
        )
    return statuses


@staff_member_required
def blacklist_status_view(request):
    context = {
        "title": "Blacklist status",
        # This page reports on one gunicorn worker's in-memory snapshot, and the request
        # lands on whichever worker the load balancer picked. Named so the template can
        # say which one, because "loaded version" is otherwise ambiguous across workers.
        "worker_pid": os.getpid(),
    }

    # A status page for Redis state has to render when Redis is down - that is precisely
    # the failure it exists to report. Everything below this line comes from Redis, so one
    # handler covers the lot.
    try:
        context["snapshot"] = _snapshot_status()
        context["curated"] = _curated_status()
        context["queue"] = _queue_status()
        context["removed_counts"] = _removed_counts(REMOVED_COUNT_DAYS)
    except RedisError as e:
        logger.exception("Could not read blacklist status from Redis")
        context["redis_error"] = str(e)

    context["tasks"] = _task_status([SNAPSHOT_TASK_NAME, PURGE_TASK_NAME])
    return render(request, "admin/blacklist_status.html", context)


@staff_member_required
def index_count_view(request):
    context = {"title": "Index count"}
    # Rendered with Redis down, like the blacklist page: the scan stalling because Redis
    # is unreachable is one of the things this page is for.
    try:
        redis = count_urls.get_redis()
        # The index this process already has open, rather than opening it again per request.
        context["scan"] = count_urls.get_scan_status(redis, search_setup.tiny_index.num_pages)
        context["published"] = count_urls.get_published_counts(redis, PUBLISHED_INDEX_COUNT_DAYS)
    except RedisError as e:
        logger.exception("Could not read the index count from Redis")
        context["redis_error"] = str(e)

    context["tasks"] = _task_status([INDEX_COUNT_TASK_NAME])
    return render(request, "admin/index_count.html", context)


# Both windows come from the expiries rather than from taste: a window wider than what Redis
# keeps shows zeros for days that were never retained, which reads as no traffic rather than
# as no data, and the two keys are not kept for the same length of time.
TRAFFIC_MAX_DAYS = TRAFFIC_EXPIRE_SECONDS // SECONDS_PER_DAY
TRAFFIC_DEFAULT_DAYS = 7
TRAFFIC_WINDOW_CHOICES = [1, 7, TRAFFIC_MAX_DAYS]
USER_AGENT_MAX_DAYS = USER_AGENT_EXPIRE_SECONDS // SECONDS_PER_DAY

# This week, still filling, and as many finished weeks as their summaries are kept for.
CALLER_WINDOWS = search_callers.SUMMARY_EXPIRE_SECONDS // (SECONDS_PER_DAY * search_callers.WINDOW_DAYS) + 1

# Enough to see the shape of the tail without putting two thousand caller-supplied strings
# through the template.
TOP_USER_AGENTS = 100

# Positions in the read_request_counts coordinate, which is (day, endpoint, headers, status).
DAY, ENDPOINT, HEADERS, STATUS = 0, 1, 2, 3


def _traffic_days(request: HttpRequest) -> list[date]:
    """The days to report on, most recent first, matching _removed_counts above."""
    try:
        requested = int(request.GET.get("days", TRAFFIC_DEFAULT_DAYS))
    except ValueError:
        requested = TRAFFIC_DEFAULT_DAYS
    days = min(max(requested, 1), TRAFFIC_MAX_DAYS)
    today = utc_today()
    return [today - timedelta(days=offset) for offset in range(days)]


def _requests_by_label(counts: dict, dimension: int, labels: list) -> dict:
    """Requests as endpoints against one dimension of the counter key.

    The three tables on this page - per day, per header combination, per status class - are
    the same table with a different column, so they are one function called three times.
    Endpoints with no traffic are left out rather than padding each table with a dozen zero
    rows, and the busiest comes first.
    """
    per_endpoint: dict[str, Counter] = defaultdict(Counter)
    for coordinate, count in counts.items():
        per_endpoint[coordinate[ENDPOINT]][coordinate[dimension]] += count

    rows = [
        {
            "endpoint": endpoint,
            "counts": [by_label[label] for label in labels],
            "total": sum(by_label.values()),
        }
        for endpoint, by_label in per_endpoint.items()
    ]
    rows.sort(key=lambda row: (-row["total"], row["endpoint"]))

    totals = [sum(by_label[label] for by_label in per_endpoint.values()) for label in labels]
    return {"labels": labels, "rows": rows, "totals": totals, "total": sum(totals)}


def _user_agents(redis_client, days: list[date], counts: dict) -> dict:
    """The most-seen user agent strings, and how much traffic they do not account for.

    The gap between the requests counted over these days and the sum of the tracked agents is
    the tail the trim dropped, and the only place a client that randomises its user agent
    shows up at all.
    """
    agent_days = days[:USER_AGENT_MAX_DAYS]
    # The limit is the window's union, not one day's trim. Each day is already read down to
    # TRACKED_USER_AGENTS of its own, so a week of browsers routinely sums to more distinct
    # strings than that; cutting the sum to one day's limit again would put the readout's own
    # cut into the gap below, where it reads as the trim's.
    tracked = read_user_agent_counts(redis_client, agent_days, TRACKED_USER_AGENTS * len(agent_days))
    tracked_total = sum(count for _, count in tracked)
    agent_day_set = set(agent_days)
    request_total = sum(count for coordinate, count in counts.items() if coordinate[DAY] in agent_day_set)

    top = [
        {
            "user_agent": user_agent,
            "count": count,
            "share": 100 * count / tracked_total if tracked_total else 0,
        }
        for user_agent, count in tracked[:TOP_USER_AGENTS]
    ]
    return {
        "days": agent_days,
        "top": top,
        "tracked": len(tracked),
        "tracked_limit": TRACKED_USER_AGENTS,
        "tracked_total": tracked_total,
        "request_total": request_total,
        "gap": request_total - tracked_total,
    }


def _callers(redis_client) -> dict:
    """Distinct callers per week, how concentrated their searches are, and how many search often.

    Weeks with no callers are left out, which before this was deployed is all of them: a row
    of zeros would read as nobody searching rather than as nothing counted.
    """
    this_window = search_callers.window_start(utc_today())
    windows = [this_window - timedelta(days=search_callers.WINDOW_DAYS * offset) for offset in range(CALLER_WINDOWS)]
    rows = []
    for window in windows:
        if window == this_window:
            totals = search_callers.read_live(
                redis_client, window, traffic.caller_window_searches(redis_client, window)
            )
        else:
            totals = search_callers.read_summary(redis_client, window)
        # Last week in the hour before it is summarised is absent too, briefly.
        if totals is None or totals["distinct"] == 0:
            continue
        searches = totals["searches"]
        rows.append(
            {
                "window": window,
                "summarised": window != this_window,
                "searches": searches,
                "distinct": totals["distinct"],
                "shares": [100 * busiest / searches if searches else 0 for busiest in totals["busiest_searches"]],
                "over": totals["over"],
            }
        )
    return {
        "rows": rows,
        "ranks": search_callers.SHARE_RANKS,
        "thresholds": search_callers.THRESHOLDS,
        "endpoints": sorted(search_callers.IDENTITY_ENDPOINTS),
        "tracked_limit": search_callers.TRACKED_CALLERS,
    }


def _api_users() -> list[dict]:
    """Users holding a search API key, plus anyone with a Polar usage subscription.

    Subscribers are included even without a key, because they are still being billed for
    the month's usage until it is reported. A subscriber at $0 has given card details but
    is still hard-capped at the free allowance.
    """
    last_key_use = (
        ApiKey.objects.filter(user=OuterRef("pk"), scopes__contains=[ApiKey.Scope.SEARCH])
        .order_by(F("last_used").desc(nulls_last=True))
        .values("last_used")[:1]
    )
    users = list(
        MwmblUser.objects.filter(
            Q(apikey__scopes__contains=[ApiKey.Scope.SEARCH]) | Q(billing__polar_subscription_id__gt="")
        )
        .distinct()
        .select_related("billing")
        .annotate(last_key_use=Subquery(last_key_use))
    )
    # One round trip for every counter rather than one per row.
    usage_keys = {user.id: quota._monthly_key(user.id) for user in users}
    usage_by_key = cache.get_many(list(usage_keys.values()))

    api_users = []
    for user in users:
        usage = usage_by_key.get(usage_keys[user.id], 0)
        billing = getattr(user, "billing", None)
        subscribed = billing is not None and billing.polar_subscription_id != ""
        spend_cents = billing.max_monthly_spend_cents if billing else 0
        if not subscribed:
            status = "no subscription"
        elif spend_cents == 0:
            status = "free"
        elif billing.cancel_at_period_end:
            status = "canceling"
        else:
            status = "active"
        api_users.append(
            {
                "user": user,
                "status": status,
                "subscribed": subscribed,
                "max_monthly_spend_cents": spend_cents,
                "monthly_cap": pricing.effective_monthly_request_cap(spend_cents),
                "usage": usage,
                "estimated_cost_cents": pricing.estimated_cost_cents(usage),
                "last_key_use": user.last_key_use,
                "current_period_end": billing.current_period_end if billing else None,
                "polar_customer_id": billing.polar_customer_id if billing else "",
            }
        )
    api_users.sort(key=lambda api_user: (api_user["estimated_cost_cents"], api_user["usage"]), reverse=True)
    return api_users


def _members() -> list[dict]:
    price_by_tier = {tier_info.tier.value: tier_info.monthly_price_pence for tier_info in TIERS}
    memberships = list(Membership.objects.select_related("user").order_by("-started"))
    usage_keys = {
        membership.user_id: quota._combined_search_monthly_key(membership.user_id) for membership in memberships
    }
    usage_by_key = cache.get_many(list(usage_keys.values()))

    return [
        {
            "user": membership.user,
            "tier": membership.get_tier_display(),
            "monthly_price_pence": price_by_tier[membership.tier],
            "combined_search_limit": combined_search_monthly_limit(membership.tier),
            "combined_search_usage": usage_by_key.get(usage_keys[membership.user_id], 0),
            "current_period_end": membership.current_period_end,
            "cancel_at_period_end": membership.cancel_at_period_end,
            "started": membership.started,
        }
        for membership in memberships
    ]


def _tier_summary(members: list[dict]) -> list[dict]:
    summary = []
    for tier_info in TIERS:
        tier_members = [member for member in members if member["tier"] == tier_info.tier.label]
        summary.append(
            {
                "tier": tier_info.tier.label,
                "count": len(tier_members),
                "monthly_price_pence": tier_info.monthly_price_pence,
                "monthly_revenue_pence": len(tier_members) * tier_info.monthly_price_pence,
            }
        )
    return summary


SEED_SEARCH_TOP_USERS = 25


def _seed_search_stats() -> dict:
    """This month's Seed Search (Combined Search) usage by signed-in users, by tier.

    Combined Search refuses API keys, so every counter belongs to a signed-in web user.
    "free" is everyone without a membership, matching COMBINED_SEARCH_MONTHLY_LIMITS. A user
    with both a paid and a volunteer tier is counted under whichever sets their limit.
    """
    counts = quota.get_all_monthly_combined_search_counts()
    users_by_id = MwmblUser.objects.in_bulk(list(counts))
    # Counters outlive deleted accounts until they expire, so skip users that no longer exist.
    counts = {user_id: count for user_id, count in counts.items() if user_id in users_by_id}
    paid_tier_by_user = dict(Membership.objects.filter(user_id__in=counts).values_list("user_id", "tier"))
    volunteer_tier_by_user = {
        user_id: volunteer_membership.tier
        for user_id, volunteer_membership in current_volunteer_memberships(list(counts)).items()
    }

    tier_names = (
        ["free"]
        + [tier_info.tier.value for tier_info in TIERS]
        + [tier_info.tier.value for tier_info in VOLUNTEER_TIERS]
    )
    by_tier = {tier: {"tier": tier, "users": 0, "queries": 0, "at_limit": 0} for tier in tier_names}
    rows = []
    for user_id, count in counts.items():
        held = [tier for tier in (paid_tier_by_user.get(user_id), volunteer_tier_by_user.get(user_id)) if tier]
        tier = max(held, key=combined_search_monthly_limit, default="free")
        limit = combined_search_monthly_limit(tier)
        tier_stats = by_tier[tier]
        tier_stats["users"] += 1
        tier_stats["queries"] += count
        tier_stats["at_limit"] += count >= limit
        rows.append({"user": users_by_id[user_id], "tier": tier, "usage": count, "limit": limit})

    for tier_stats in by_tier.values():
        tier_stats["limit"] = combined_search_monthly_limit(tier_stats["tier"])

    rows.sort(key=lambda row: row["usage"], reverse=True)
    return {
        "users": len(counts),
        "queries": sum(counts.values()),
        "at_limit": sum(tier_stats["at_limit"] for tier_stats in by_tier.values()),
        "by_tier": list(by_tier.values()),
        "top_users": rows[:SEED_SEARCH_TOP_USERS],
    }


@staff_member_required
def search_traffic_view(request):
    days = _traffic_days(request)
    context = {
        "title": "Search traffic",
        "days": days,
        "window_choices": TRAFFIC_WINDOW_CHOICES,
        "max_days": TRAFFIC_MAX_DAYS,
        "user_agent_max_days": USER_AGENT_MAX_DAYS,
        "top_user_agents": TOP_USER_AGENTS,
        # Off means the page is telling the truth about Redis and nothing about the traffic,
        # which is not something a reader should have to infer from empty rows.
        "counting_enabled": settings.SEARCH_TRAFFIC_COUNTING,
    }

    # As on the blacklist page: everything below this line comes from Redis, and a page about
    # what Redis holds has to render when Redis is down.
    try:
        redis_client = traffic.get_redis()
        counts = read_request_counts(redis_client, days)
        context["by_day"] = _requests_by_label(counts, DAY, days)
        context["by_headers"] = _requests_by_label(counts, HEADERS, HEADER_LABELS)
        context["by_status"] = _requests_by_label(counts, STATUS, STATUS_LABELS)
        context["user_agents"] = _user_agents(redis_client, days, counts)
        context["callers"] = _callers(redis_client)
    except RedisError as e:
        logger.exception("Could not read search traffic from Redis")
        context["redis_error"] = str(e)

    return render(request, "admin/search_traffic.html", context)


PROVIDER_COST_MAX_DAYS = provider_usage.EXPIRE_SECONDS // SECONDS_PER_DAY
PROVIDER_COST_DEFAULT_DAYS = 30
PROVIDER_COST_WINDOW_CHOICES = [7, PROVIDER_COST_DEFAULT_DAYS, PROVIDER_COST_MAX_DAYS]
CHART_HEIGHT_PX = 220


def _provider_cost_days(request: HttpRequest) -> list[date]:
    """The days to report on, oldest first, so the chart reads left to right."""
    try:
        requested = int(request.GET.get("days", PROVIDER_COST_DEFAULT_DAYS))
    except ValueError:
        requested = PROVIDER_COST_DEFAULT_DAYS
    count = min(max(requested, 1), PROVIDER_COST_MAX_DAYS)
    today = utc_today()
    return [today - timedelta(days=offset) for offset in reversed(range(count))]


def _provider_cost_chart(days: list[date], usage: dict, metric: str) -> dict:
    """One stacked bar per day, a segment per provider, scaled to the busiest day."""
    bars = []
    for day in days:
        segments = []
        for provider, label in provider_usage.PROVIDER_LABELS.items():
            counts = usage[day][provider]
            cost = provider_usage.cost_gbp(provider, counts[provider_usage.CALLS])
            value = counts[provider_usage.CALLS] if metric == "calls" else cost
            segments.append(
                {
                    "provider": provider,
                    "label": label,
                    "colour": provider_usage.PROVIDER_COLOURS[provider],
                    "value": value,
                    "cost_gbp": cost,
                    **counts,
                }
            )
        bars.append({"day": day, "segments": segments, "total": sum(segment["value"] for segment in segments)})

    busiest = max((bar["total"] for bar in bars), default=0)
    for bar in bars:
        bar["height_px"] = round(bar["total"] / busiest * CHART_HEIGHT_PX) if busiest else 0
        for segment in bar["segments"]:
            segment["height_px"] = round(segment["value"] / busiest * CHART_HEIGHT_PX) if busiest else 0
    return {"bars": bars, "busiest": busiest}


def _provider_totals(days: list[date], usage: dict) -> list[dict]:
    totals = []
    for provider, label in provider_usage.PROVIDER_LABELS.items():
        calls = sum(usage[day][provider][provider_usage.CALLS] for day in days)
        failures = sum(usage[day][provider][provider_usage.FAILURES] for day in days)
        cost = provider_usage.cost_gbp(provider, calls)
        totals.append(
            {
                "provider": provider,
                "label": label,
                "colour": provider_usage.PROVIDER_COLOURS[provider],
                "calls": calls,
                "failures": failures,
                "price_per_1000_gbp": provider_usage.PRICE_PER_1000_QUERIES_GBP[provider],
                "cost_gbp": cost,
            }
        )
    return totals


@staff_member_required
def provider_costs_view(request):
    metric = "calls" if request.GET.get("metric") == "calls" else "cost"
    days = _provider_cost_days(request)
    context = {
        "title": "Provider costs",
        "days": days,
        "metric": metric,
        "window_choices": PROVIDER_COST_WINDOW_CHOICES,
        "chart_height_px": CHART_HEIGHT_PX,
        "counting_enabled": settings.PROVIDER_USAGE_COUNTING,
        "providers": [
            {"label": label, "colour": provider_usage.PROVIDER_COLOURS[provider]}
            for provider, label in provider_usage.PROVIDER_LABELS.items()
        ],
    }

    try:
        usage = provider_usage.read_usage(traffic.get_redis(), days)
    except RedisError as e:
        logger.exception("Could not read provider usage from Redis")
        context["redis_error"] = str(e)
    else:
        totals = _provider_totals(days, usage)
        context["chart"] = _provider_cost_chart(days, usage, metric)
        context["totals"] = totals
        context["total_cost_gbp"] = sum(total["cost_gbp"] for total in totals)
        # Newest first, the way the traffic page lists its days.
        context["by_day"] = [
            {"day": bar["day"], "segments": bar["segments"]} for bar in reversed(context["chart"]["bars"])
        ]

    return render(request, "admin/provider_costs.html", context)


@staff_member_required
def paying_users_view(request):
    api_users = _api_users()
    members = _members()
    tier_summary = _tier_summary(members)
    # Members still paying out the current period after cancelling are counted: they have paid.
    context = {
        "title": "Paying users",
        "api_users": api_users,
        "api_subscribed_count": sum(1 for api_user in api_users if api_user["subscribed"]),
        "api_billed_count": sum(1 for api_user in api_users if api_user["estimated_cost_cents"] > 0),
        "api_estimated_revenue_cents": sum(api_user["estimated_cost_cents"] for api_user in api_users),
        "members": members,
        "tier_summary": tier_summary,
        "seed_search": _seed_search_stats(),
        "membership_revenue_pence": sum(tier["monthly_revenue_pence"] for tier in tier_summary),
        "free_keyed_monthly_limit": pricing.FREE_KEYED_MONTHLY_LIMIT,
        "price_per_1000_queries_cents": pricing.PRICE_PER_1000_QUERIES_CENTS,
    }
    return render(request, "admin/paying_users.html", context)


WORST_AGREEMENT_ROLE_TITLES = {
    worst_agreements.SUBMITTER: "Its copies, submitted over other crawlers'",
    worst_agreements.STORED: "Other crawlers' copies, submitted over its own",
}
WORST_AGREEMENT_BUCKET_LABELS = {bucket.name: bucket.label for bucket in worst_agreements.BUCKETS}


@staff_member_required
def worst_agreements_view(request):
    username = request.GET.get("username", "").strip()
    week_choices = range(worst_agreements.KEPT_WINDOWS)
    weeks_ago_param = request.GET.get("weeks_ago", "0")
    if weeks_ago_param not in {str(choice) for choice in week_choices}:
        return HttpResponseBadRequest(f"weeks_ago must be a whole number below {worst_agreements.KEPT_WINDOWS}")
    weeks_ago = int(weeks_ago_param)
    window = search_callers.window_start(utc_today()) - timedelta(weeks=weeks_ago)
    context = {
        "title": "Worst agreements",
        "username": username,
        "window": window,
        "weeks_ago": weeks_ago,
        "week_choices": week_choices,
        "per_bucket": worst_agreements.WORST_PER_BUCKET,
    }
    if not username:
        return render(request, "admin/worst_agreements.html", context)

    crawler = MwmblUser.objects.filter(username=username).first()
    if crawler is None:
        context["not_found"] = True
        return render(request, "admin/worst_agreements.html", context)

    try:
        by_role = worst_agreements.read_worst_agreements(worst_agreements.get_redis(), crawler.id, window)
    except RedisError as e:
        logger.exception("Could not read the worst agreements from Redis")
        context["redis_error"] = str(e)
        return render(request, "admin/worst_agreements.html", context)

    other_ids = {
        entry["other_user_id"] for by_bucket in by_role.values() for entries in by_bucket.values() for entry in entries
    }
    # The index keeps the ids of deleted users, so some have no name left.
    usernames = dict(MwmblUser.objects.filter(id__in=other_ids).values_list("id", "username"))
    context["roles"] = [
        {
            "title": WORST_AGREEMENT_ROLE_TITLES[role],
            "submitter": role == worst_agreements.SUBMITTER,
            "buckets": [
                {
                    "label": WORST_AGREEMENT_BUCKET_LABELS[bucket],
                    "entries": [
                        entry
                        | {
                            "other_username": usernames.get(
                                entry["other_user_id"], f"deleted user {entry['other_user_id']}"
                            )
                        }
                        for entry in entries
                    ],
                }
                for bucket, entries in by_bucket.items()
                if entries
            ],
        }
        for role, by_bucket in by_role.items()
    ]
    context["empty"] = not any(role["buckets"] for role in context["roles"])
    return render(request, "admin/worst_agreements.html", context)


QUEUE_OVERFLOW_MAX_DAYS = queue_overflow.EXPIRE_SECONDS // SECONDS_PER_DAY
QUEUE_OVERFLOW_DEFAULT_DAYS = 30
QUEUE_OVERFLOW_WINDOW_CHOICES = [7, QUEUE_OVERFLOW_DEFAULT_DAYS, QUEUE_OVERFLOW_MAX_DAYS]
QUEUE_OVERFLOW_TOP_USERS = 20


def _queue_overflow_days(request: HttpRequest) -> list[date]:
    """The days to report on, oldest first, so the chart reads left to right."""
    try:
        requested = int(request.GET.get("days", QUEUE_OVERFLOW_DEFAULT_DAYS))
    except ValueError:
        requested = QUEUE_OVERFLOW_DEFAULT_DAYS
    count = min(max(requested, 1), QUEUE_OVERFLOW_MAX_DAYS)
    today = utc_today()
    return [today - timedelta(days=offset) for offset in reversed(range(count))]


@staff_member_required
def crawler_queue_overflow_view(request):
    days = _queue_overflow_days(request)
    context = {
        "title": "Crawler queue overflow",
        "days": days,
        "window_choices": QUEUE_OVERFLOW_WINDOW_CHOICES,
        "chart_height_px": CHART_HEIGHT_PX,
    }

    try:
        overflow = queue_overflow.read_queue_overflow(traffic.get_redis(), days)
    except RedisError as e:
        logger.exception("Could not read crawler queue overflow from Redis")
        context["redis_error"] = str(e)
        return render(request, "admin/crawler_queue_overflow.html", context)

    rows = [
        {
            "day": day,
            "users": len(overflow[day]["dropped_by_user"]),
            "devices": overflow[day]["devices"],
            "dropped": sum(overflow[day]["dropped_by_user"].values()),
        }
        for day in days
    ]
    most_users = max(row["users"] for row in rows)
    for row in rows:
        row["height_px"] = round(row["users"] / most_users * CHART_HEIGHT_PX) if most_users else 0

    dropped_by_user = queue_overflow.dropped_by_user_over(overflow)
    top_user_ids = sorted(dropped_by_user, key=dropped_by_user.get, reverse=True)[:QUEUE_OVERFLOW_TOP_USERS]
    usernames = dict(MwmblUser.objects.filter(id__in=top_user_ids).values_list("id", "username"))
    context["chart"] = {"bars": rows, "most_users": most_users}
    # Newest first, the way the other status pages list their days.
    context["by_day"] = list(reversed(rows))
    context["top_users"] = [
        {"user_id": user_id, "username": usernames.get(user_id), "dropped": dropped_by_user[user_id]}
        for user_id in top_user_ids
    ]
    return render(request, "admin/crawler_queue_overflow.html", context)
