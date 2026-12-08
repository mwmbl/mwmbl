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
import subprocess
import tempfile
from pathlib import Path
from typing import Iterator

import pytest
from django.conf import settings
from django_redis import get_redis_connection

from mwmbl.apps import create_index
from mwmbl.indexer import index_client
from mwmbl.indexer.index_server import IndexServer
from mwmbl.tinysearchengine.indexer import Document, TinyIndex


def pytest_sessionstart(session):
    """Create the test search index before collection, which imports mwmbl.search_setup."""
    create_index(settings.INDEX_NAME, settings.NUM_PAGES)


INDEX_SERVER_CRATE = Path(__file__).parent.parent / "rust" / "index_server"


@pytest.fixture(scope="session")
def index_server_binary() -> str:
    """The index server's executable, built from this checkout."""
    subprocess.run(
        ["cargo", "build", "--locked", "--manifest-path", str(INDEX_SERVER_CRATE / "Cargo.toml")], check=True
    )
    return str(INDEX_SERVER_CRATE / "target" / "debug" / "mwmbl-index-server")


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


class _ServersOnDemand(dict):
    """index_client._served for the tests: a server is started for any index file the
    first time a test writes it, as mwmbl.main or `serving` would run one in production."""

    def __init__(self, binary: str, socket_dir: Path):
        super().__init__()
        self.binary = binary
        self.socket_dir = socket_dir
        self.servers: list[tuple[IndexServer, index_client.IndexClient]] = []
        self.main_index_only = False

    def __missing__(self, index_path: str) -> index_client.IndexClient:
        main_index_path = os.path.abspath(os.path.join(settings.DATA_PATH, settings.INDEX_NAME))
        if not os.path.exists(index_path) or (self.main_index_only and index_path != main_index_path):
            raise KeyError(index_path)
        socket_path = str(self.socket_dir / f"{len(self.servers)}.sock")
        server = IndexServer(
            self.binary, socket_path, index_path, 2, settings.INDEX_TERM_IDF_PATH, settings.INDEX_NUM_TERMS
        )
        client = index_client.IndexClient(socket_path)
        self.servers.append((server, client))
        self[index_path] = client
        return client

    def stop(self):
        # Every server is stopped before any failure is reported, so none is left running.
        stopped_cleanly = []
        for server, client in self.servers:
            client.close()
            stopped_cleanly.append(server.stop(10) and server.process.returncode == 0)
        assert all(stopped_cleanly), "an index server exited early or with an error"


@pytest.fixture(autouse=True)
def index_servers(index_server_binary, settings, monkeypatch) -> Iterator[_ServersOnDemand]:
    """Every index write goes through an index server, so each test gets one on demand for
    each file it writes, stopped when the test ends."""
    settings.INDEX_SERVER_BINARY = index_server_binary
    with tempfile.TemporaryDirectory() as socket_dir:
        servers = _ServersOnDemand(index_server_binary, Path(socket_dir))
        monkeypatch.setattr(index_client, "_served", servers)
        yield servers
        servers.stop()


@pytest.fixture
def only_the_main_index_served(index_servers):
    """For code that must run a server of its own (`serving`) on any other file: without it,
    its writes to that file fail as they would in production."""
    index_servers.main_index_only = True


@pytest.fixture
def index_server(tmp_path, settings) -> str:
    """A new, empty main index, with the settings pointed at it. Its server starts on the
    first write."""
    index_path = str(tmp_path / "index.tinysearch")
    TinyIndex.create(Document, index_path, num_pages=64, page_size=4096)
    settings.DATA_PATH, settings.INDEX_NAME = os.path.split(index_path)
    return index_path
