import json
import re
from datetime import date, datetime, timedelta, timezone
from logging import getLogger

from allauth.account.models import EmailAddress
from django.db import models
from django.db.models import Count, Exists, OuterRef, Sum
from django.db.models.functions import TruncWeek
from pydantic import BaseModel
from redis import Redis

from mwmbl.count_urls import get_counts, get_domain_result_count, get_published_counts
from mwmbl.crawler.batch import MAX_ERROR_TAG_LENGTH, Results
from mwmbl.models import SEED_CRAWLER_USERNAME, MwmblUser, SeedDomain, UserStats
from mwmbl.utils import utc_today
from mwmbl.volunteer_membership import update_volunteer_memberships

logger = getLogger(__name__)

USERS_KEY = "users-{date}"
RESULTS_COUNT_KEY = "results-count-{date}"
USER_RESULTS_COUNT_KEY = "user-results-count-{date}"
DATASET_QUERIES_COUNT_KEY = "dataset-queries-count-{date}"
DATASET_RESULTS_COUNT_KEY = "dataset-results-count-{date}"
DATASET_SEARCHES_COUNT_KEY = "dataset-searches-count-{date}"
DATASET_SUCCESSFUL_SEARCHES_COUNT_KEY = "dataset-successful-searches-count-{date}"
DATASET_USERS_KEY = "dataset-users-{date}"
BLACKLISTED_REMOVED_COUNT_KEY = "blacklisted-removed-count-{date}"
CRAWLER_VERSION_RESULTS_KEY = "crawler-version-results-{date}"
CRAWLER_VERSION_DEVICES_KEY = "crawler-version-devices-{date}:{version}"
UNKNOWN_CRAWLER_VERSION = "unknown"
# ASCII digits only, and few of them: \d matches digits that int() rejects, and int() rejects
# very long digit strings.
RELEASED_CRAWLER_VERSION = re.compile(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}")

# Versioned with the shape of what is cached, so a deploy that changes the shape never reads a
# payload written by the previous release, which would fail validation.
USERS_REGISTERED_WEEKLY_KEY = "users-registered-weekly-v2-{week_start}"
# Dated, so a payload built before UTC midnight is never served after it.
STATS_CACHE_KEY = "stats-payload-v3-{date}"
LEADERBOARD_CACHE_KEY = "leaderboard-{period}-{date}"

LONG_EXPIRE_SECONDS = 60 * 60 * 24 * 30
# The public stats page is requested far more often than its numbers change, and building it
# reads many counters and sums over the user table, so it is served from Redis between rebuilds.
STATS_CACHE_SECONDS = 60 * 60
# The all-time board sums every user's daily rows - the heaviest query on the page - and a day's
# movement barely changes the top 100, so it is rebuilt once a day. Yesterday's board cannot change
# once the day is over, so it is cached for as long.
ALL_TIME_LEADERBOARD_CACHE_SECONDS = 60 * 60 * 24
USERS_REGISTERED_WEEKLY_EXPIRE_SECONDS = 60 * 60
REGISTRATION_WEEKS = 52
INDEX_HISTORY_DAYS = 365


class WeeklyRegistrations(BaseModel):
    """Registrations per week, split by whether the user has since verified their email.

    Most bot sign-ups never verify, so the unverified count is where they show up. Verification is
    read when the counts are built, not at sign-up, so people who verify a few days late move from
    unverified to verified: the latest week or two overstate the unverified share.
    """

    verified: dict[str, int]
    unverified: dict[str, int]

    def total(self) -> dict[str, int]:
        return {week: count + self.unverified[week] for week, count in self.verified.items()}


class DomainStats(BaseModel):
    domain_name: str
    num_index_results: int


class IndexMeasurement(BaseModel):
    """The size of the index as measured by one finished scan, which is about weekly."""

    date: str
    urls: int
    domains: int
    results: int


class CrawlerVersionDay(BaseModel):
    crawlers: int
    results: int


class CrawlerVersionRow(BaseModel):
    version: str
    days: list[CrawlerVersionDay]


class CrawlerVersionSpread(BaseModel):
    dates: list[date]
    rows: list[CrawlerVersionRow]
    total_crawlers: list[int]


def _version_sort_key(version: str) -> tuple[int, ...]:
    """Orders numerically, so 0.10.0 sorts above 0.9.0."""
    return tuple(int(part) for part in version.split("."))


class MwmblStats(BaseModel):
    users_crawled_daily: dict[str, int]
    users_crawled_30d: int
    results_indexed_daily: dict[str, int]
    top_user_results: list[tuple[str, int]]
    urls_in_index_daily: dict[str, int]
    domains_in_index_daily: dict[str, int]
    results_in_index_daily: dict[str, int]
    dataset_queries_daily: dict[str, int]
    dataset_results_daily: dict[str, int]
    dataset_searches_daily: dict[str, int]
    dataset_successful_searches_daily: dict[str, int]
    dataset_users_daily: dict[str, int]
    # Always empty: kept for one release because front-ends older than mwmbl/front-end#94 read it
    # unguarded and would 500 without it.
    blacklisted_results_removed_daily: dict[str, int]
    # Verified plus unverified, kept for front-ends that predate the split.
    users_registered_weekly: dict[str, int]
    users_verified_weekly: dict[str, int]
    users_unverified_weekly: dict[str, int]
    seed_searches_total: int
    seed_pages_indexed_total: int
    seed_sites_discovered_total: int
    index_history: list[IndexMeasurement]


# New stats we want per domain:
# - Number of results in index
# - Number of links to this domain in URL queue
# - Best score of links for this domain in URL queue
# - Number of URLs crawled for this domain today:
#   - Total - done
#   - Number of successes - done
#   - Number of timeouts
#   - Number of 404s
#   - Number excluded by robots.txt
#   - Number of other errors
# - Number of internal and external links to this domain crawled today
#   - Number of links excluded because they've already been crawled
# - Number of external links extracted from this domain today
# -


class StatsManager:
    def __init__(self, redis: Redis):
        self.redis = redis

    def get_stats(self) -> MwmblStats:
        cache_key = STATS_CACHE_KEY.format(date=utc_today())
        cached = self.redis.get(cache_key)
        if cached is not None:
            return MwmblStats.model_validate_json(cached)

        stats = self._build_stats()
        self.redis.set(cache_key, stats.model_dump_json(), ex=STATS_CACHE_SECONDS)
        return stats

    def _build_stats(self) -> MwmblStats:
        date_time = datetime.now(timezone.utc)
        date = date_time.date()

        users_crawled_daily = {}
        results_indexed_daily = {}
        dataset_queries_daily = {}
        dataset_results_daily = {}
        dataset_searches_daily = {}
        dataset_successful_searches_daily = {}
        dataset_users_daily = {}

        # Collect all unique users over 30 days for users_crawled_30d
        keys = [USERS_KEY.format(date=date - timedelta(days=i)) for i in range(30)]
        all_users = self.redis.sunion(keys)

        for i in range(29, -1, -1):
            date_i = date - timedelta(days=i)

            user_day_count_key = USERS_KEY.format(date=date_i)
            user_day_count = self.redis.scard(user_day_count_key)
            users_crawled_daily[str(date_i)] = user_day_count

            result_count_key = RESULTS_COUNT_KEY.format(date=date_i)
            result_count = self.redis.get(result_count_key)
            if result_count is None:
                result_count = 0
            results_indexed_daily[str(date_i)] = result_count

            dataset_queries_count_key = DATASET_QUERIES_COUNT_KEY.format(date=date_i)
            dataset_queries_count = self.redis.get(dataset_queries_count_key)
            if dataset_queries_count is None:
                dataset_queries_count = 0
            dataset_queries_daily[str(date_i)] = dataset_queries_count

            dataset_results_count_key = DATASET_RESULTS_COUNT_KEY.format(date=date_i)
            dataset_results_count = self.redis.get(dataset_results_count_key)
            if dataset_results_count is None:
                dataset_results_count = 0
            dataset_results_daily[str(date_i)] = dataset_results_count

            dataset_searches_daily[str(date_i)] = int(
                self.redis.get(DATASET_SEARCHES_COUNT_KEY.format(date=date_i)) or 0
            )
            dataset_successful_searches_daily[str(date_i)] = int(
                self.redis.get(DATASET_SUCCESSFUL_SEARCHES_COUNT_KEY.format(date=date_i)) or 0
            )
            dataset_users_daily[str(date_i)] = self.redis.scard(DATASET_USERS_KEY.format(date=date_i))

        index_stats = get_counts()

        user_results_count_key = USER_RESULTS_COUNT_KEY.format(date=date_time.date())
        user_results_counts = self.redis.zrevrange(user_results_count_key, 0, 100, withscores=True)

        registrations = self.get_users_registered_weekly()

        return MwmblStats(
            users_crawled_daily=users_crawled_daily,
            users_crawled_30d=len(all_users),
            results_indexed_daily=results_indexed_daily,
            top_user_results=user_results_counts,
            dataset_queries_daily=dataset_queries_daily,
            dataset_results_daily=dataset_results_daily,
            dataset_searches_daily=dataset_searches_daily,
            dataset_successful_searches_daily=dataset_successful_searches_daily,
            dataset_users_daily=dataset_users_daily,
            blacklisted_results_removed_daily={},
            users_registered_weekly=registrations.total(),
            users_verified_weekly=registrations.verified,
            users_unverified_weekly=registrations.unverified,
            **self.get_seed_search_totals(),
            index_history=self.get_index_history(),
            **index_stats,
        )

    def get_index_history(self) -> list[IndexMeasurement]:
        """Each published index measurement of the last year, oldest first."""
        published = get_published_counts(self.redis, INDEX_HISTORY_DAYS)
        return [
            IndexMeasurement(
                date=str(measurement["date"]),
                urls=measurement["urls"],
                domains=measurement["domains"],
                results=measurement["results"],
            )
            for measurement in reversed(published)
        ]

    def get_seed_search_totals(self) -> dict[str, int]:
        """Seed Search activity across all users, all time: the sums of what each user's own
        stats page shows. There is no per-day record, so these are aggregates only."""
        user_totals = MwmblUser.objects.aggregate(
            searches=Sum("seed_searches"), pages_indexed=Sum("seed_search_pages_indexed")
        )
        return {
            "seed_searches_total": user_totals["searches"] or 0,
            "seed_pages_indexed_total": user_totals["pages_indexed"] or 0,
            "seed_sites_discovered_total": SeedDomain.objects.count(),
        }

    def get_cached_leaderboard(self, period: str) -> list[tuple[str, int]]:
        """The "yesterday" or "all" leaderboard, rebuilt at most once per UTC day."""
        cache_key = LEADERBOARD_CACHE_KEY.format(period=period, date=utc_today())
        cached = self.redis.get(cache_key)
        if cached is not None:
            return [(username, score) for username, score in json.loads(cached)]

        if period == "yesterday":
            leaderboard = self.get_leaderboard_for_date(utc_today() - timedelta(days=1))
        elif period == "all":
            leaderboard = self.get_all_time_leaderboard()
        else:
            raise ValueError(f"Unknown leaderboard period: {period}")
        self.redis.set(cache_key, json.dumps(leaderboard), ex=ALL_TIME_LEADERBOARD_CACHE_SECONDS)
        return leaderboard

    def get_users_registered_weekly(self) -> WeeklyRegistrations:
        """Registrations per week for the last year, keyed by the Monday starting each week, split by
        whether each user has verified their email as of now.

        Cached in Redis because it scans the user table on every stats request otherwise.
        """
        today = utc_today()
        this_week_start = today - timedelta(days=today.weekday())
        # Keyed by week so a new week never serves the previous week's window from cache.
        cache_key = USERS_REGISTERED_WEEKLY_KEY.format(week_start=this_week_start)
        cached = self.redis.get(cache_key)
        if cached is not None:
            return WeeklyRegistrations.model_validate_json(cached)

        first_week_start = this_week_start - timedelta(weeks=REGISTRATION_WEEKS - 1)
        verified_email = EmailAddress.objects.filter(user=OuterRef("pk"), verified=True)
        weekly_counts = (
            MwmblUser.objects.filter(date_joined__date__gte=first_week_start)
            .exclude(username=SEED_CRAWLER_USERNAME)
            .annotate(week=TruncWeek("date_joined"), is_verified=Exists(verified_email))
            .values("week", "is_verified")
            .annotate(num_users=Count("id"))
        )
        counts_by_week_and_status = {
            (row["week"].date(), row["is_verified"]): row["num_users"] for row in weekly_counts
        }

        week_starts = [first_week_start + timedelta(weeks=i) for i in range(REGISTRATION_WEEKS)]
        registrations = WeeklyRegistrations(
            verified={str(week): counts_by_week_and_status.get((week, True), 0) for week in week_starts},
            unverified={str(week): counts_by_week_and_status.get((week, False), 0) for week in week_starts},
        )

        self.redis.set(cache_key, registrations.model_dump_json(), ex=USERS_REGISTERED_WEEKLY_EXPIRE_SECONDS)
        return registrations

    def get_user_stats(self, username: str) -> dict:
        """Per-user stats for the last 30 days from the UserStats table."""
        date = utc_today()
        results_indexed_daily = {}
        for i in range(29, -1, -1):
            date_i = date - timedelta(days=i)
            stat = UserStats.objects.filter(user__username=username, date=date_i).first()
            results_indexed_daily[str(date_i)] = stat.num_results if stat else 0

        return {
            "username": username,
            "results_indexed_daily": results_indexed_daily,
            "results_indexed_today": results_indexed_daily[str(date)],
        }

    def get_stats_for_domain(self, host: str) -> DomainStats:
        return DomainStats(domain_name=host, num_index_results=get_domain_result_count(host))

    def get_leaderboard_for_date(self, target_date: date) -> list[tuple[str, int]]:
        """Get leaderboard for a specific date from the UserStats table."""
        results = UserStats.objects.filter(date=target_date).select_related("user").order_by("-num_results")[:100]
        return [(stat.user.username, stat.num_results) for stat in results]

    def get_all_time_leaderboard(self) -> list[tuple[str, int]]:
        """Get all-time leaderboard by querying the UserStats table."""
        results = (
            UserStats.objects.values("user__username")
            .annotate(total_results=Sum("num_results"))
            .order_by("-total_results")[:100]
        )
        return [(row["user__username"], row["total_results"]) for row in results]

    def record_results(self, results: Results, user: MwmblUser, num_results: int) -> None:
        """Count num_results, the URLs the submission added to the index, not len(results.results).
        A crawler resubmits whatever the index did not keep, and repeats a URL once for each term
        it holds it under, so counting what it sent counts the same pages round after round."""
        today = utc_today()

        users_key = USERS_KEY.format(date=today)
        self.redis.sadd(users_key, user.username)
        self.redis.expire(users_key, LONG_EXPIRE_SECONDS)

        self._record_crawler_version(results, user, today, num_results)

        # Still an active crawler, but one that added nothing gets no leaderboard entry or row.
        if num_results == 0:
            return

        result_count_key = RESULTS_COUNT_KEY.format(date=today)
        self.redis.incrby(result_count_key, num_results)
        self.redis.expire(result_count_key, LONG_EXPIRE_SECONDS)

        user_result_count_key = USER_RESULTS_COUNT_KEY.format(date=today)
        self.redis.zincrby(user_result_count_key, num_results, user.username)
        self.redis.expire(user_result_count_key, LONG_EXPIRE_SECONDS)

        # Persist to Postgres for all-time leaderboard.
        updated = UserStats.objects.filter(
            user=user,
            date=today,
        ).update(num_results=models.F("num_results") + num_results)

        if updated == 0:
            UserStats.objects.create(
                user=user,
                date=today,
                num_results=num_results,
            )

        update_volunteer_memberships(user, today)

    def _record_crawler_version(self, results: Results, user: MwmblUser, today: date, num_results: int) -> None:
        # The version is client-supplied, so only release-shaped ones get a label of their own:
        # anything else would let a client mint a new row, and new Redis keys, per request.
        claimed_version = results.crawler_version or ""
        version = claimed_version if RELEASED_CRAWLER_VERSION.fullmatch(claimed_version) else UNKNOWN_CRAWLER_VERSION

        version_results_key = CRAWLER_VERSION_RESULTS_KEY.format(date=today)
        self.redis.hincrby(version_results_key, version, num_results)
        self.redis.expire(version_results_key, LONG_EXPIRE_SECONDS)

        # A crawler is its user and device name, not its API key: one key can serve several
        # crawlers and one user can hold several keys. Crawlers sending no device name count
        # as one per user.
        device_name = (results.device_name or "")[:MAX_ERROR_TAG_LENGTH]
        crawler_id = f"{user.id}:{device_name}"
        version_devices_key = CRAWLER_VERSION_DEVICES_KEY.format(date=today, version=version)
        self.redis.sadd(version_devices_key, crawler_id)
        self.redis.expire(version_devices_key, LONG_EXPIRE_SECONDS)

    def get_crawler_version_spread(self, days: int) -> CrawlerVersionSpread:
        """Crawlers and results per crawler version for each of the last `days` days, oldest first.

        A crawler that changed version during a day is counted under both, so the per-day
        total is the distinct crawlers across all versions rather than the column sum.
        """
        today = utc_today()
        dates = [today - timedelta(days=offset) for offset in range(days - 1, -1, -1)]
        results_by_date = {day: self.redis.hgetall(CRAWLER_VERSION_RESULTS_KEY.format(date=day)) for day in dates}

        all_versions = {version for counts in results_by_date.values() for version in counts}
        known_versions = sorted(all_versions - {UNKNOWN_CRAWLER_VERSION}, key=_version_sort_key, reverse=True)
        unknown_versions = [UNKNOWN_CRAWLER_VERSION] if UNKNOWN_CRAWLER_VERSION in all_versions else []

        ordered_versions = known_versions + unknown_versions
        pipeline = self.redis.pipeline(transaction=False)
        for version in ordered_versions:
            for day in dates:
                pipeline.scard(CRAWLER_VERSION_DEVICES_KEY.format(date=day, version=version))
        crawler_counts = iter(pipeline.execute())

        rows = []
        for version in ordered_versions:
            version_days = [
                CrawlerVersionDay(crawlers=next(crawler_counts), results=int(results_by_date[day].get(version, 0)))
                for day in dates
            ]
            rows.append(CrawlerVersionRow(version=version, days=version_days))

        total_crawlers = []
        for day in dates:
            day_keys = [
                CRAWLER_VERSION_DEVICES_KEY.format(date=day, version=version) for version in results_by_date[day]
            ]
            total_crawlers.append(len(self.redis.sunion(day_keys)) if day_keys else 0)

        return CrawlerVersionSpread(dates=dates, rows=rows, total_crawlers=total_crawlers)

    def record_blacklisted_removed(self, num_results: int) -> None:
        """Record documents removed from the index by the background blacklist purge.

        This is the only visibility we have on the purge loop: retrieval filters
        blacklisted domains out of results whether or not the removal ever happens, so
        a count that stays at zero while queries are being filtered means the loop is
        broken.
        """
        blacklisted_removed_count_key = BLACKLISTED_REMOVED_COUNT_KEY.format(date=utc_today())
        self.redis.incrby(blacklisted_removed_count_key, num_results)
        self.redis.expire(blacklisted_removed_count_key, LONG_EXPIRE_SECONDS)

    def record_dataset(self, hashed_dataset) -> None:
        """Record dataset statistics from a dataset submission."""
        # Parse the date from the dataset
        try:
            dataset_date = date.fromisoformat(hashed_dataset.date)
        except ValueError:
            # If date parsing fails, use current date
            dataset_date = utc_today()

        # Count queries
        num_queries = len(hashed_dataset.queryDataset)
        dataset_queries_count_key = DATASET_QUERIES_COUNT_KEY.format(date=dataset_date)
        self.redis.incrby(dataset_queries_count_key, num_queries)
        self.redis.expire(dataset_queries_count_key, LONG_EXPIRE_SECONDS)

        # Count successful search results (exclude unsuccessful attempts)
        num_successful_results = 0
        for search_result_set in hashed_dataset.searchResults:
            if search_result_set.success:
                num_successful_results += len(search_result_set.results)

        dataset_results_count_key = DATASET_RESULTS_COUNT_KEY.format(date=dataset_date)
        self.redis.incrby(dataset_results_count_key, num_successful_results)
        self.redis.expire(dataset_results_count_key, LONG_EXPIRE_SECONDS)

        # Searches attempted, not just results: most failures used to be invisible, and the
        # success rate is what says whether the extension's search sources are working.
        num_searches = len(hashed_dataset.searchResults)
        num_successful_searches = sum(
            1 for search_result_set in hashed_dataset.searchResults if search_result_set.success
        )
        for key_template, count in [
            (DATASET_SEARCHES_COUNT_KEY, num_searches),
            (DATASET_SUCCESSFUL_SEARCHES_COUNT_KEY, num_successful_searches),
        ]:
            key = key_template.format(date=dataset_date)
            self.redis.incrby(key, count)
            self.redis.expire(key, LONG_EXPIRE_SECONDS)

        dataset_users_key = DATASET_USERS_KEY.format(date=dataset_date)
        self.redis.sadd(dataset_users_key, hashed_dataset.user_id_hash)
        self.redis.expire(dataset_users_key, LONG_EXPIRE_SECONDS)
