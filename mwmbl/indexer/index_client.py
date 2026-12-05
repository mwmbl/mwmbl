"""
A client of the Rust index server (rust/index_server). It listens on a Unix socket in this
container - see mwmbl.main.
"""

import os
import time
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timezone
from functools import cache
from logging import getLogger
from typing import Any, NamedTuple, Optional

import httpx
from django.conf import settings

from mwmbl.indexer.agreement import Agreement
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
                    return response.json()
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


@cache
def _index_client(socket_path: str) -> IndexClient:
    return IndexClient(socket_path)


# A client's pooled connections must not be shared by a forked child, such as a gunicorn
# worker forked from a master that had made one, so each process makes its own.
os.register_at_fork(after_in_child=_index_client.cache_clear)


def get_index_client() -> IndexClient:
    """This process's client of the server at INDEX_SERVER_SOCKET. It blocks, so an async
    caller must run it in a thread."""
    return _index_client(settings.INDEX_SERVER_SOCKET)
