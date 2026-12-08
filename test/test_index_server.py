"""The Rust index server, run as its executable."""

import os
import signal
import struct
import subprocess
import time

import httpx
import pytest

from mwmbl.indexer import index_server as index_server_module
from mwmbl.indexer.index_server import IndexServer
from mwmbl.tinysearchengine.indexer import Document, DocumentState, TinyIndex


@pytest.fixture
def index_server(tmp_path, index_server_binary):
    index_path = str(tmp_path / "index.tinysearch")
    socket_path = str(tmp_path / "index.sock")
    TinyIndex.create(Document, index_path, num_pages=64, page_size=4096)
    process = subprocess.Popen([index_server_binary, socket_path, index_path, "2"])
    client = httpx.Client(transport=httpx.HTTPTransport(uds=socket_path), base_url="http://index-server")
    deadline = time.monotonic() + 30
    while not os.path.exists(socket_path):
        assert process.poll() is None and time.monotonic() < deadline, "The index server did not start"
        time.sleep(0.05)
    yield client, index_path
    client.close()
    process.terminate()
    assert process.wait(10) == 0


def test_python_reads_the_pages_the_server_writes(index_server):
    client, index_path = index_server
    document = {"title": "Rust", "url": "https://rust-lang.org/", "extract": "rust is a language"}
    with TinyIndex(Document, index_path) as index:
        page = index.get_key_page_index("rust")
    curated = {**document, "title": "The Rust Book", "url": "https://doc.rust-lang.org/", "term": "rust", "state": 7}

    indexed = client.post("/v1/documents", json={"documents": [document]})
    pages = client.post("/v1/pages", json={"pages": {str(page): [curated]}})

    assert indexed.status_code == 200, indexed.text
    assert pages.status_code == 200, pages.text
    with TinyIndex(Document, index_path) as index:
        retrieved = index.retrieve("rust")
    assert {(document.url, document.term, document.state) for document in retrieved} == {
        ("https://rust-lang.org/", "rust", None),
        ("https://doc.rust-lang.org/", "rust", DocumentState.ORGANIC_APPROVED),
    }


def test_a_server_that_dies_stops_gunicorn_and_says_so_when_stopped(tmp_path, monkeypatch, index_server_binary):
    signals = []
    monkeypatch.setattr(index_server_module.os, "kill", lambda pid, sig: signals.append((pid, sig)))
    server = IndexServer(index_server_binary, str(tmp_path / "index.sock"), str(tmp_path / "missing.tinysearch"), 2)

    server.watch()
    stopped = server.stop(1)

    assert signals == [(os.getpid(), signal.SIGTERM)]
    assert stopped is False


def test_given_an_idf_table_documents_are_filed_under_their_top_terms(tmp_path, index_server_binary):
    index_path = str(tmp_path / "index.tinysearch")
    socket_path = str(tmp_path / "index.sock")
    TinyIndex.create(Document, index_path, num_pages=64, page_size=4096)
    # A table of no terms, so every term has the default IDF, 1.0 in steps of 1/1024.
    term_idf_path = tmp_path / "term-idf.bin"
    term_idf_path.write_bytes(b"mwmblidf" + struct.pack("<IHHQ", 1, 1024, 0, 0))
    server = IndexServer(index_server_binary, socket_path, index_path, 2, str(term_idf_path), 2)
    client = httpx.Client(transport=httpx.HTTPTransport(uds=socket_path), base_url="http://index-server")
    document = {"title": "Rust", "url": "https://rust-lang.org/", "extract": "rust is a language"}

    deadline = time.monotonic() + 30
    while not os.path.exists(socket_path):
        assert server.process.poll() is None and time.monotonic() < deadline, "The index server did not start"
        time.sleep(0.05)
    indexed = client.post("/v1/documents", json={"documents": [document]})
    client.close()
    server.stop(10)

    assert indexed.status_code == 200, indexed.text
    # The title's term scores 3 and the URL's 2, of which "rust-lang org" sorts last.
    assert indexed.json()["new_page_doc_counts"] == {"rust": 1, "rust-lang org": 1}
