"""A blacklist representation the search path can afford to consult on every query.

The blacklist providers in blacklist_providers.py are built for the indexing path: the
remote-list ones download tens of megabytes and parse them into a Python set of ~1.3M
domain strings. That is fine for a batch job but wrong for search in two ways:

  * Memory. The combined HaGeZi tif_medium + Block List Project adult list is 1,338,063
    unique domains, which costs ~156 MB as a set[str] - and gunicorn runs
    (cpu_count * 2 + 1) workers, so on an 8-core box that would be ~2.6 GB of duplicated
    domain strings.
  * Latency. RemoteListBlacklistProvider fetches lazily, so the first query in each
    worker - and the first query after the module cache expires - would block on a
    multi-megabyte HTTP download with a 60 second timeout. That is exactly the failure
    mode that commit c28be4e was fixing.

So the query path never fetches, parses or holds the domain strings. A background task
(mwmbl.background.refresh_blacklist_snapshot) does that work once, hashes every domain to
a 64-bit integer, and publishes the sorted array to Redis as one ~11 MB blob. Workers
load the blob into a numpy array and answer membership with a vectorised binary search:
10.7 MB resident, and ~94 us to classify the ~200 distinct domains of a typical query -
noise next to the index page reads and the Wikipedia call the same request already makes.

Hashing rather than storing the domains is what buys the 15x memory saving. It costs
exactness in principle: two different domains could collide and a clean domain be treated
as blacklisted. With 64-bit hashes over 1.3M entries the chance any given lookup collides
is ~7e-14, i.e. it will not happen.

Only the *remote* lists go in the snapshot. BuiltInRulesBlacklistProvider (the regex,
EXCLUDED_DOMAINS, the numeric-subdomain heuristic and the hn_top_domains trust exemption)
is cheap and stays a local in-process check, so editing mwmbl/settings.py takes effect on
deploy instead of waiting for the next snapshot refresh. Evaluating them as
`built_in_rules OR snapshot` reproduces CombinedBlacklistProvider's semantics exactly.

Curated domains - the ones a moderator has approved, see mwmbl.curated_domains - are
subtracted here, at build time, rather than being checked per query. The remote lists are
maintained for DNS ad-blocking and their false positives are wrong for a search index, so
an approval has to remove the domain from the blacklist outright. Dropping the hash while
the snapshot is built means the query path stays a single binary search with no database
access, and every worker picks the exemption up with the next snapshot. The cost is that an
approval only takes effect on the next rebuild, which is why approving a submission
schedules one (mwmbl.signals).
"""

import hashlib
import threading
import time
from logging import getLogger
from typing import Iterable, Optional

import mmh3
import numpy as np
import redis
from django.conf import settings
from django.core.cache import cache

from mwmbl.blocked_urls import key_hash_input, url_hash_input
from mwmbl.curated_domains import get_curated_domains
from mwmbl.indexer.blacklist import get_default_blacklist_provider
from mwmbl.indexer.blacklist_providers import (
    BlacklistProvider,
    BuiltInRulesBlacklistProvider,
    CombinedBlacklistProvider,
    RemoteListBlacklistProvider,
    domain_and_parents,
    domains_to_unblock,
)
from mwmbl.models import BlockedUrl

logger = getLogger(__name__)


BLOCKED_URL_HASHES_CACHE_KEY = "blocked-url-hashes"
BLOCKED_URL_HASHES_CACHE_TIMEOUT = 300
SNAPSHOT_KEY = "blacklist:domain-hashes:v1"
SNAPSHOT_VERSION_KEY = "blacklist:domain-hashes:v1:version"

# Hashes are stored little-endian so the blob is portable between machines.
HASH_DTYPE = np.dtype(np.uint64).newbyteorder("<")


_redis: Optional[redis.Redis] = None


def get_redis() -> redis.Redis:
    """Binary-safe Redis connection - the snapshot blob is not text."""
    global _redis
    if _redis is None:
        _redis = redis.from_url(settings.REDIS_URL)
    return _redis


def hash_domain(domain: str) -> int:
    return mmh3.hash64(domain, signed=False)[0]


def hash_domains(domains: Iterable[str]) -> np.ndarray:
    return np.fromiter((hash_domain(d) for d in domains), dtype=HASH_DTYPE)


# ---------------------------------------------------------------------------
# Write side - runs in the background task only
# ---------------------------------------------------------------------------


def collect_remote_domains(provider: BlacklistProvider) -> set[str]:
    """Every domain from the remote lists reachable from this provider.

    Walks CombinedBlacklistProvider recursively so callers can just hand over
    get_default_blacklist_provider() without knowing how it is composed. Providers that
    are not remote lists (the built-in rules) have no enumerable domain set and are
    skipped - they are evaluated locally instead, see the module docstring.

    A failed fetch propagates rather than contributing an empty set: the union of the
    lists is what gets published, so one list silently returning nothing would replace
    every worker's snapshot with one missing hundreds of thousands of domains.
    """
    if isinstance(provider, CombinedBlacklistProvider):
        domains = set()
        for sub_provider in provider.providers:
            domains |= collect_remote_domains(sub_provider)
        return domains
    if isinstance(provider, RemoteListBlacklistProvider):
        return provider._get_blacklisted_domains()
    return set()


def get_blocked_url_keys() -> list[str]:
    # The standalone crawler publishes its own snapshot with no database, see curated_domains.
    if not settings.HAS_DATABASE:
        return []
    # The key rather than the url column, which a classifier shortens for a URL too long for it.
    return list(BlockedUrl.objects.filter(overridden=False).values_list("key", flat=True))


def get_published_blocked_url_hashes() -> list[str]:
    """The blocks in force, for crawlers to enforce, as the hashes the snapshot holds for them, in hex.

    Hashes rather than URLs because the list is public, and a list of the pages blocked for child abuse or
    bomb-making would be a directory of them. A crawler hashes a URL's key the same way to look it up.

    Cached, so a fleet of crawlers polling for them costs one database read every few minutes.
    """
    hashes = cache.get(BLOCKED_URL_HASHES_CACHE_KEY)
    if hashes is None:
        hashes = sorted(f"{hash_domain(key_hash_input(key)):016x}" for key in get_blocked_url_keys())
        cache.set(BLOCKED_URL_HASHES_CACHE_KEY, hashes, BLOCKED_URL_HASHES_CACHE_TIMEOUT)
    return hashes


def build_snapshot(provider: BlacklistProvider) -> bytes:
    """Download/parse the remote lists and return the sorted hash array as bytes.

    Curated domains are removed from the listed set first - see the module docstring.
    """
    listed_domains = collect_remote_domains(provider)
    unblocked = domains_to_unblock(get_curated_domains())
    domains = listed_domains - unblocked
    num_unblocked = len(listed_domains) - len(domains)
    blocked_url_keys = get_blocked_url_keys()
    all_hashes = np.concatenate([hash_domains(domains), hash_domains(key_hash_input(key) for key in blocked_url_keys)])
    hashes = np.unique(all_hashes)  # np.unique sorts, which is what we need
    logger.info(
        "Built blacklist snapshot: %d domains and %d URLs, %d unique hashes, %.1f MB; %d entries removed by "
        "curated domains",
        len(domains),
        len(blocked_url_keys),
        len(hashes),
        hashes.nbytes / 1e6,
        num_unblocked,
    )
    return hashes.astype(HASH_DTYPE).tobytes()


def publish_snapshot(blob: bytes, redis_client: Optional[redis.Redis] = None) -> str:
    """Publish the blob and return its version.

    The version is a content hash, so a refresh that produces an identical snapshot does
    not make every worker re-download 11 MB. Blob first, then version: a worker that sees
    a new version is then guaranteed to find the matching blob.
    """
    redis_client = redis_client if redis_client is not None else get_redis()
    version = hashlib.sha256(blob).hexdigest()
    redis_client.set(SNAPSHOT_KEY, blob)
    redis_client.set(SNAPSHOT_VERSION_KEY, version)
    logger.info("Published blacklist snapshot version %s (%.1f MB)", version[:12], len(blob) / 1e6)
    return version


def refresh_snapshot(provider: Optional[BlacklistProvider] = None, redis_client: Optional[redis.Redis] = None) -> str:
    if provider is None:
        provider = get_default_blacklist_provider()
    blob = build_snapshot(provider)
    return publish_snapshot(blob, redis_client)


# ---------------------------------------------------------------------------
# Read side - runs in every search worker
# ---------------------------------------------------------------------------


class SnapshotBlacklist(BlacklistProvider):
    """Membership queries against the published snapshot, plus the local built-in rules.

    One instance per process. Nothing here ever blocks a request on the network: the
    snapshot is refreshed by a daemon thread, and the array is swapped in by plain
    attribute assignment (atomic in CPython), so an in-flight query simply finishes
    against the previous array.
    """

    def __init__(self, built_in_rules: Optional[BlacklistProvider] = None, redis_client: Optional[redis.Redis] = None):
        self._built_in_rules = built_in_rules if built_in_rules is not None else BuiltInRulesBlacklistProvider()
        self._redis = redis_client
        self._array: Optional[np.ndarray] = None
        self._version: Optional[str] = None
        self._last_checked: float = 0.0
        self._loading = False
        self._lock = threading.Lock()

    @property
    def loaded(self) -> bool:
        return self._array is not None

    @property
    def loaded_version(self) -> Optional[str]:
        """The version of the snapshot this process is filtering against, if any."""
        return self._version

    @property
    def num_domains(self) -> int:
        """How many domain hashes this process has loaded."""
        array = self._array
        return 0 if array is None else len(array)

    def _get_redis(self) -> redis.Redis:
        return self._redis if self._redis is not None else get_redis()

    def load_now(self) -> bool:
        """Synchronously fetch the snapshot if its version has changed. Returns True if
        the in-memory array was replaced."""
        try:
            client = self._get_redis()
            version = client.get(SNAPSHOT_VERSION_KEY)
        except Exception:
            logger.warning("Could not read blacklist snapshot version from Redis", exc_info=True)
            return False

        if version is None:
            # Production Redis runs allkeys-lru, so the snapshot can be evicted. Keep
            # whatever we already have rather than falling back to an empty array, which
            # would silently disable filtering; the refresh task will republish it.
            logger.warning("Blacklist snapshot missing from Redis (evicted?); keeping the loaded copy")
            return False

        version = version.decode() if isinstance(version, bytes) else version
        if version == self._version:
            return False

        try:
            blob = client.get(SNAPSHOT_KEY)
        except Exception:
            logger.warning("Could not read blacklist snapshot from Redis", exc_info=True)
            return False

        if not blob:
            logger.warning("Blacklist snapshot version %s present but blob is missing", version[:12])
            return False

        if len(blob) % HASH_DTYPE.itemsize != 0:
            # np.frombuffer would raise, and this runs at import time via search_setup, so
            # a truncated blob would stop every web worker from starting. The published
            # snapshot is always a whole number of hashes, so this means a bad write.
            logger.error(
                "Blacklist snapshot version %s is %d bytes, not a multiple of %d; ignoring it",
                version[:12],
                len(blob),
                HASH_DTYPE.itemsize,
            )
            return False

        array = np.frombuffer(blob, dtype=HASH_DTYPE)
        self._array = array
        self._version = version
        logger.info("Loaded blacklist snapshot version %s: %d domains", version[:12], len(array))
        return True

    def _maybe_refresh(self):
        """Kick off a refresh in the background if it has been long enough."""
        interval = settings.BLACKLIST_SNAPSHOT_CHECK_SECONDS
        if time.monotonic() - self._last_checked < interval:
            return

        with self._lock:
            if time.monotonic() - self._last_checked < interval or self._loading:
                return
            self._last_checked = time.monotonic()
            self._loading = True

        if self._array is None:
            # Logged here rather than per query: this is once per check interval, which
            # is often enough to be noticed and rare enough not to drown the logs.
            logger.error("No blacklist snapshot has loaded; filtering on built-in rules only")

        def load():
            try:
                self.load_now()
            finally:
                self._loading = False

        try:
            threading.Thread(target=load, name="blacklist-snapshot-refresh", daemon=True).start()
        except RuntimeError:
            # The thread never ran, so nothing will clear _loading, and _maybe_refresh
            # would then return early for the life of the process - this worker would
            # keep filtering against whatever snapshot it last managed to load.
            self._loading = False
            logger.exception("Could not start the blacklist snapshot refresh thread")

    def filter_blacklisted(self, domains: Iterable[str]) -> set[str]:
        """Return the subset of these domains that are blacklisted."""
        domains = list(dict.fromkeys(domains))  # de-duplicate, keeping order for zip below
        if not domains:
            return set()

        self._maybe_refresh()

        blacklisted = {d for d in domains if self._built_in_rules.is_domain_blacklisted(d)}

        array = self._array  # read once: a background refresh may swap it mid-call
        if array is None or len(array) == 0:
            # An empty array is not the same as no array, and it cannot go through the
            # search below: clamping an out-of-range position to index 0 needs there to be
            # an index 0. Nothing is a member of an empty snapshot anyway.
            return blacklisted

        remaining = [d for d in domains if d not in blacklisted]
        if not remaining:
            return blacklisted

        # The lists hold apex rules, so a domain is blacklisted if it *or any parent* is
        # listed - see domain_and_parents. Every candidate goes into one flat array so
        # this stays a single vectorised search; candidate_domains maps each hit back to
        # the domain that was asked about. A typical host contributes 2-3 candidates.
        candidates = []
        candidate_domains = []
        for domain in remaining:
            for candidate in domain_and_parents(domain):
                candidates.append(candidate)
                candidate_domains.append(domain)

        found = self._in_array(array, hash_domains(candidates))
        blacklisted.update(domain for domain, hit in zip(candidate_domains, found) if hit)
        return blacklisted

    @staticmethod
    def _in_array(array: np.ndarray, hashes: np.ndarray) -> np.ndarray:
        positions = np.searchsorted(array, hashes)
        # searchsorted can return len(array) for a hash above every entry; clamp so the
        # lookup below stays in bounds. Index 0 is always a safe stand-in because the
        # equality check is what decides membership.
        positions[positions >= len(array)] = 0
        return array[positions] == hashes

    def is_url_blocked(self, url: str) -> bool:
        return url in self.filter_blocked_urls([url])

    def filter_blocked_urls(self, urls: Iterable[str]) -> set[str]:
        """Return the subset of these URLs a moderator has blocked, see mwmbl.blocked_urls.

        Hashing one URL costs about the same as hashing a domain, so this roughly doubles the
        ~94us a query already spends on its domains.
        """
        urls = list(dict.fromkeys(urls))
        array = self._array
        if not urls or array is None or len(array) == 0:
            return set()

        found = self._in_array(array, hash_domains(url_hash_input(url) for url in urls))
        return {url for url, hit in zip(urls, found) if hit}

    def is_domain_blacklisted(self, domain: str) -> bool:
        return domain in self.filter_blacklisted([domain])


_snapshot_blacklist: Optional[SnapshotBlacklist] = None


def get_snapshot_blacklist() -> SnapshotBlacklist:
    """The per-process singleton, shared by search_setup and the background tasks."""
    global _snapshot_blacklist
    if _snapshot_blacklist is None:
        _snapshot_blacklist = SnapshotBlacklist()
        _snapshot_blacklist.load_now()
    return _snapshot_blacklist
