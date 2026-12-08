"""
A client of the Rust index server (rust/index_server), which is the only writer of an index
file. The main index's server listens on a Unix socket in this container - see mwmbl.main.
An offline tool writing a file of its own runs a server on it with `serving`.
"""

import os
import tempfile
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from functools import cache
from logging import getLogger
from typing import Any, Iterator, NamedTuple, Optional

import httpx
from django.conf import settings

from mwmbl.indexer.agreement import Agreement
from mwmbl.indexer.index_server import IndexServer
from mwmbl.tinysearchengine.indexer import Document

logger = getLogger(__name__)

# A request that times out and one that runs out of retries each fit inside gunicorn's
# 120 s worker timeout, so a web request gets an error rather than a killed worker.
TIMEOUT_SECONDS = 40
RETRY_SECONDS = 40
FIRST_BACKOFF_SECONDS = 0.5
MAX_BACKOFF_SECONDS = 10


class IndexServerUnavailable(Exception):
    """The server did not answer within RETRY_SECONDS."""


# Here rather than in index_batches, which imports this module.
class IndexedURLs(NamedTuple):
    stored: set[str]
    """URLs of the documents written, now on at least one of their pages."""
    new: set[str]
    """Of those, the URLs none of their pages held beforehand."""


class IndexedDocuments(NamedTuple):
    end_time: datetime
    new_page_doc_counts: Counter
    agreements: list[Agreement]
    """One for each submitted URL another crawler's stored copy of was met."""
    urls: IndexedURLs


def _document_json(document: Document) -> dict[str, Any]:
    return {key: value for key, value in asdict(document).items() if value is not None}


class IndexClient:
    def __init__(self, socket_path: str):
        transport = httpx.HTTPTransport(uds=socket_path)
        self.client = httpx.Client(transport=transport, base_url="http://index-server", timeout=TIMEOUT_SECONDS)

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._send(path, body).json()

    def _send(self, path: str, body: dict[str, Any]) -> httpx.Response:
        """Retries while the server restarts or has yet to take its lock, then raises.

        A connection dropped mid-request may follow a write the server applied, and the
        retry applies it again. Merging the same documents twice leaves the pages as once,
        but the second answer counts their URLs as held, so new_urls can be undercounted.
        A timeout is not retried, since the write may still be queued.
        """
        deadline = time.monotonic() + RETRY_SECONDS
        backoff = FIRST_BACKOFF_SECONDS
        while True:
            try:
                response = self.client.post(path, json=body)
                if response.status_code != httpx.codes.SERVICE_UNAVAILABLE:
                    response.raise_for_status()
                    return response
                failure = response.text
            except httpx.TimeoutException as error:
                raise IndexServerUnavailable(f"{path}: {error!r}") from error
            # ReadError and WriteError include a pooled connection the server had closed.
            except (httpx.ConnectError, httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError) as error:
                failure = repr(error)
            if time.monotonic() + backoff > deadline:
                raise IndexServerUnavailable(f"{path}: {failure}")
            logger.warning("Index server unavailable for %s, retrying: %s", path, failure)
            time.sleep(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)

    def close(self):
        self.client.close()

    def index_documents(self, documents: list[Document]) -> IndexedDocuments:
        result = self._post("/v1/documents", {"documents": [_document_json(document) for document in documents]})
        agreements = [Agreement(**agreement) for agreement in result["agreements"]]
        urls = IndexedURLs(set(result["stored_urls"]), set(result["new_urls"]))
        return IndexedDocuments(datetime.now(timezone.utc), Counter(result["new_page_doc_counts"]), agreements, urls)

    def index_pages(self, page_documents: dict[int, list[Document]], mark_synced_term: Optional[str] = None) -> Counter:
        pages = {
            page: [_document_json(document) for document in documents] for page, documents in page_documents.items()
        }
        result = self._post("/v1/pages", {"pages": pages, "mark_synced_term": mark_synced_term})
        return Counter(result["new_page_doc_counts"])

    def retrieve(self, terms: list[str]) -> dict[str, list[Document]]:
        results = self._post("/v1/retrieve", {"terms": terms})["results"]
        return {term: [Document(**item) for item in items] for term, items in results.items()}

    def remove(self, pairs: list[tuple[str, str]]) -> int:
        """Removes each (term, URL) from the documents the term retrieves, and returns how
        many distinct URLs were removed."""
        documents = [{"term": term, "url": url} for term, url in pairs]
        return self._post("/v1/remove", {"documents": documents})["num_removed"]

    def purge(self, documents: list[Document]) -> int:
        """Removes each document's URL from every term it is filed under - those the server
        files it under, and its own term if it has one - and returns how many distinct URLs
        were removed."""
        return self._post("/v1/purge", {"documents": [_document_json(document) for document in documents]})[
            "num_removed"
        ]

    def read_pages(self, start_page: int, num_pages: int) -> bytes:
        """The bytes of the pages from start_page on, as they are in the file. The server
        reads each page after any write to it queued before, so none is half-written."""
        return self._send("/v1/read", {"start_page": start_page, "num_pages": num_pages}).content


@cache
def _index_client(socket_path: str) -> IndexClient:
    return IndexClient(socket_path)


# A client's pooled connections must not be shared by a forked child, such as a gunicorn
# worker forked from a master that had made one, so each process makes its own.
os.register_at_fork(after_in_child=_index_client.cache_clear)


# The clients of the servers `serving` runs, by the absolute path of the file each serves.
_served: dict[str, IndexClient] = {}


def client_for(index_path: str | os.PathLike) -> IndexClient:
    """The client of the server that writes `index_path`: one `serving` runs on it, or else,
    for the main index, the one at INDEX_SERVER_SOCKET. It blocks, so an async caller must run
    it in a thread."""
    path = os.path.abspath(index_path)
    try:
        return _served[path]
    except KeyError:
        pass
    main_index_path = os.path.abspath(os.path.join(settings.DATA_PATH, settings.INDEX_NAME))
    if path != main_index_path:
        raise ValueError(f"No index server serves {index_path}")
    return _index_client(settings.INDEX_SERVER_SOCKET)


@contextmanager
def serving(index_path: str | os.PathLike) -> Iterator[IndexClient]:
    """Run an index server on `index_path` for the length of the block, for an offline tool
    writing a file of its own. Writes to the file go through it. The server waits for any
    other process holding the file to let go before it writes."""
    path = os.path.abspath(index_path)
    with tempfile.TemporaryDirectory() as socket_dir:
        socket_path = os.path.join(socket_dir, "index.sock")
        server = IndexServer(
            settings.INDEX_SERVER_BINARY,
            socket_path,
            path,
            settings.INDEX_SERVER_THREADS,
            settings.INDEX_TERM_IDF_PATH,
            settings.INDEX_NUM_TERMS,
        )
        client = IndexClient(socket_path)
        _served[path] = client
        try:
            yield client
        except BaseException:
            # The block's own error says what went wrong, even if the server is why.
            server.stop(settings.INDEX_SERVER_STOP_SECONDS)
            raise
        else:
            if not server.stop(settings.INDEX_SERVER_STOP_SECONDS):
                raise IndexServerUnavailable(f"The index server for {path} exited before the block ended")
        finally:
            del _served[path]
            client.close()
