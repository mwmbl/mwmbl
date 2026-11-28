"""Pytest configuration shared across the test suite.

The `blockbuster` fixture installs BlockBuster, which monkey-patches the
stdlib blocking primitives (`socket`, `time.sleep`, file I/O…) and raises
when they are called from a running event loop. Use it in async tests that
exercise code which must not block — particularly Super Search.

We also enable asyncio debug mode and lower `slow_callback_duration` so any
callback that runs longer than 100 ms triggers a warning. Combined with
`-W error::RuntimeWarning` (set per test if desired), this catches most
accidental sync calls leaking into async paths.
"""

import os
from typing import NamedTuple

import pytest
from django.conf import settings
from django_redis import get_redis_connection

from mwmbl.apps import create_index
from mwmbl.indexer import index_client
from mwmbl.main import IndexServerProcess
from mwmbl.tinysearchengine.indexer import Document, TinyIndex

INDEX_SERVER_NUM_PAGES = 64
INDEX_SERVER_PAGE_SIZE = 4096


def pytest_sessionstart(session):
    """Create the test search index before collection, which imports mwmbl.search_setup."""
    create_index(settings.INDEX_NAME, settings.NUM_PAGES)


@pytest.fixture
def blockbuster():
    """Detect blocking calls made from inside the event loop during the test."""
    try:
        from blockbuster import blockbuster_ctx
    except ImportError:  # pragma: no cover
        pytest.skip("blockbuster not installed")
    with blockbuster_ctx() as bb:
        yield bb


@pytest.fixture
def async_debug_loop(event_loop):
    """Enable asyncio debug mode and a strict slow-callback threshold."""
    event_loop.set_debug(True)
    event_loop.slow_callback_duration = 0.1
    yield event_loop


@pytest.fixture
def redis_cache(settings):
    """Point the default cache at a real Redis, emptied before and after the test.

    The test settings use LocMemCache, which can't run the Lua scripts some quota
    counters rely on for atomicity. TEST_REDIS_URL names a Redis database the tests
    may flush, so it must not be one holding data you want to keep.
    """
    redis_url = os.environ["TEST_REDIS_URL"]
    settings.CACHES = {
        "default": {
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": redis_url,
            "OPTIONS": {"CLIENT_CLASS": "django_redis.client.DefaultClient"},
        }
    }
    connection = get_redis_connection("default")
    connection.flushdb()
    yield connection
    connection.flushdb()


class IndexServer(NamedTuple):
    socket_path: str
    index_path: str
    """Served as "main"."""


@pytest.fixture
def index_server(tmp_path, settings):
    """The Rust index server on a new index, started as mwmbl.main starts it, and the
    settings pointed at it. RUN_INDEX_SERVER is left for the test to turn on."""
    index_path = str(tmp_path / "index.tinysearch")
    socket_path = str(tmp_path / "index.sock")
    TinyIndex.create(Document, index_path, num_pages=INDEX_SERVER_NUM_PAGES, page_size=INDEX_SERVER_PAGE_SIZE)
    settings.INDEX_SERVER_SOCKET = socket_path
    settings.DATA_PATH, settings.INDEX_NAME = os.path.split(index_path)
    process = IndexServerProcess(socket_path, [("main", index_path)], 2)
    yield IndexServer(socket_path, index_path)
    index_client._index_client.cache_clear()
    process.stop(10)
    assert process.process.exitcode == 0
