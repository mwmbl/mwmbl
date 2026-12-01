"""Keeping the pages of a TinyIndex dump the evaluation queries read, and production's retrieval over them."""

import io
import json

import pytest
import zstandard

from mwmbl.rankeval.evaluation.old_index_pages import (
    MANIFEST_FILE,
    ExtractedPages,
    candidates,
    extract,
    open_dump,
    retrieval_keys,
)
from mwmbl.tinysearchengine.completer import Completer
from mwmbl.tinysearchengine.indexer import Document, PageError, TinyIndex

NUM_PAGES = 64
QUERIES = ["apple pie", "banana"]


@pytest.fixture(scope="module")
def completer() -> Completer:
    return Completer()


@pytest.fixture
def index_path(tmp_path, completer):
    """An index holding documents for every key the queries read, and for a key they don't."""
    path = tmp_path / "index.tinysearch"
    TinyIndex.create(Document, str(path), num_pages=NUM_PAGES, page_size=4096)
    keys = sorted(retrieval_keys(QUERIES, completer)) + ["cherry"]
    with TinyIndex(Document, path, mode="w") as index:
        for key in keys:
            page = index.get_key_page_index(key)
            stored = index.get_page(page)
            document = Document(f"About {key}", f"https://{key.replace(' ', '-')}.com/", f"All about {key}", 1.0, key)
            index.store_in_page(page, stored + [document])
    return path


def compressed(path) -> io.BytesIO:
    return io.BytesIO(zstandard.ZstdCompressor().compress(path.read_bytes()))


def test_extracted_pages_give_production_the_same_candidates(tmp_path, index_path, completer):
    pages_dir = tmp_path / "pages"
    dump = zstandard.ZstdDecompressor().stream_reader(compressed(index_path))

    manifest = extract(dump, QUERIES, pages_dir, allow_truncated=False)

    with TinyIndex(Document, index_path) as full, ExtractedPages(pages_dir) as extracted:
        expected = list(candidates(full, completer, QUERIES))
        actual = list(candidates(extracted, completer, QUERIES))
    assert actual == expected
    assert any(line["results"] for line in actual)
    assert manifest["missing"] == []
    assert len(manifest["pages"]) < NUM_PAGES


def test_a_page_not_extracted_fails_as_unreadable(tmp_path, index_path):
    pages_dir = tmp_path / "pages"
    extract(open(index_path, "rb"), QUERIES, pages_dir, allow_truncated=False)

    with ExtractedPages(pages_dir) as extracted:
        unread_key = next(
            key
            for key in (f"other{number}" for number in range(1000))
            if extracted.get_key_page_index(key) not in extracted.pages
        )
        with pytest.raises(PageError):
            extracted.get_page(extracted.get_key_page_index(unread_key))
        assert extracted.retrieve(unread_key) == []


def test_a_truncated_dump_fails_unless_allowed(tmp_path, index_path):
    half = index_path.read_bytes()[: 4096 + NUM_PAGES // 2 * 4096]

    with pytest.raises(ValueError, match="ended before"):
        extract(io.BytesIO(half), QUERIES, tmp_path / "strict", allow_truncated=False)
    manifest = extract(io.BytesIO(half), QUERIES, tmp_path / "lenient", allow_truncated=True)

    assert manifest["missing"]
    assert all(page >= NUM_PAGES // 2 for page in manifest["missing"])
    assert json.loads((tmp_path / "lenient" / MANIFEST_FILE).read_text()) == manifest


def test_open_dump_decompresses_zst_files(tmp_path, index_path):
    zst_path = tmp_path / "dump.zst"
    zst_path.write_bytes(compressed(index_path).getvalue())

    with open_dump(str(zst_path)) as dump:
        assert dump.read(4096) == index_path.read_bytes()[:4096]
