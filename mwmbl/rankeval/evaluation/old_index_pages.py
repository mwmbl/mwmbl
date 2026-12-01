"""Production's retrieval over a TinyIndex dump, without unpacking the whole dump.

A dump is ~419 GB uncompressed, but the evaluation queries read only a few thousand of its
pages: one for each of their terms, the completions of their last term, and their bigrams.
`extract` streams the dump once and keeps just those pages; `candidates` then runs
production's own retrieval (Ranker.retrieve) over them for each query.

    uv run python -m mwmbl.rankeval.evaluation.old_index_pages extract dump.zst queries.jsonl pages/
    uv run python -m mwmbl.rankeval.evaluation.old_index_pages candidates pages/ queries.jsonl production.jsonl

The dump is a .zst file or, given as `-`, an uncompressed index on stdin. queries.jsonl is
what `tantivy_eval queries` writes. Each candidates line is {"query", "retriever", "results"},
the results being every page production retrieves for the query, before ranking.

A dump that ends early, such as a slice of the first pages of an index, fails unless
`--allow-truncated` is given; then the missing pages are listed in pages/pages.json, and
reading one logs an error and finds nothing, as an unreadable page does in production.
"""

import json
import os
import sys
from argparse import ArgumentParser
from bisect import bisect_left
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import BinaryIO

import django
import zstandard

# Nothing here needs the database or Redis, and the test settings start Django without either.
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "mwmbl.settings_test")
django.setup()

# Ranker reaches Django models through rank -> blacklist_snapshot, so Django is set up first.
from mwmbl.tinysearchengine.completer import Completer  # noqa: E402
from mwmbl.tinysearchengine.indexer import (  # noqa: E402
    METADATA_SIZE,
    Document,
    PageError,
    TinyIndex,
    TinyIndexMetadata,
    key_page_index,
    read_index_page,
)
from mwmbl.tinysearchengine.rank import Ranker  # noqa: E402

PAGES_FILE = "pages.tinysearch"
MANIFEST_FILE = "pages.json"
CHUNK_PAGES = 1024
PROGRESS_BYTES = 10 * 1024**3


class KeyRecorder:
    """Stands in for a TinyIndex, recording the keys Ranker.retrieve reads and finding nothing."""

    def __init__(self):
        self.keys: set[str] = set()

    def retrieve(self, key: str) -> list[Document]:
        self.keys.add(key)
        return []


def retrieval_keys(queries: Iterable[str], completer: Completer) -> set[str]:
    """Every key production's retrieval reads from the index for these queries."""
    recorder = KeyRecorder()
    ranker = Ranker(recorder, completer)
    for query in queries:
        ranker.retrieve(query)
    return recorder.keys


def read_up_to(stream: BinaryIO, size: int) -> bytes:
    """Up to size bytes, fewer only at the end of the stream: a decompressor's reads come up short."""
    parts = []
    remaining = size
    while remaining > 0:
        part = stream.read(remaining)
        if not part:
            break
        parts.append(part)
        remaining -= len(part)
    return b"".join(parts)


def read_metadata(dump: BinaryIO) -> tuple[bytes, TinyIndexMetadata]:
    header = read_up_to(dump, METADATA_SIZE)
    if len(header) < METADATA_SIZE:
        raise ValueError(f"The dump ends after {len(header)} bytes, inside its metadata")
    return header, TinyIndexMetadata.from_bytes(header.rstrip(b"\x00"))


def copy_pages(dump: BinaryIO, wanted: list[int], page_size: int, output: BinaryIO) -> list[int]:
    """Copy the wanted pages, sorted, from the dump after its metadata to output, in order.

    Returns the pages found, which are all of them unless the dump ends early. Reading stops
    once the last wanted page is copied.
    """
    found = []
    first_page = 0
    position = 0
    next_progress = PROGRESS_BYTES
    while position < len(wanted):
        chunk = read_up_to(dump, CHUNK_PAGES * page_size)
        num_pages = len(chunk) // page_size
        end_page = first_page + num_pages
        while position < len(wanted) and wanted[position] < end_page:
            page = wanted[position]
            offset = (page - first_page) * page_size
            output.write(chunk[offset : offset + page_size])
            found.append(page)
            position += 1
        first_page = end_page
        if first_page * page_size >= next_progress:
            print(f"Read {first_page * page_size / 1024**3:.0f} GiB, {len(found)} pages", file=sys.stderr)
            next_progress += PROGRESS_BYTES
        if len(chunk) < CHUNK_PAGES * page_size:
            break
    return found


def extract(dump: BinaryIO, queries: list[str], output_dir: Path, allow_truncated: bool) -> dict:
    """Write the pages the queries read to output_dir, as an index that ExtractedPages opens."""
    header, metadata = read_metadata(dump)
    keys = retrieval_keys(queries, Completer())
    wanted = sorted({key_page_index(key, metadata.num_pages) for key in keys})
    output_dir.mkdir(parents=True, exist_ok=True)
    with open(output_dir / PAGES_FILE, "wb") as output:
        output.write(header)
        found = copy_pages(dump, wanted, metadata.page_size, output)
    missing = sorted(set(wanted) - set(found))
    if missing and not allow_truncated:
        raise ValueError(f"The dump ended before {len(missing)} of the {len(wanted)} pages wanted")
    manifest = {"num_queries": len(queries), "num_keys": len(keys), "pages": found, "missing": missing}
    (output_dir / MANIFEST_FILE).write_text(json.dumps(manifest))
    return manifest


class ExtractedPages(TinyIndex):
    """The pages extract kept, read as the whole index they came from.

    Pages are stored in order after the original metadata, so a page's place in the file is
    its rank among the pages kept. A page that wasn't kept fails like an unreadable one.
    """

    def __init__(self, directory: Path):
        super().__init__(Document, directory / PAGES_FILE)
        manifest = json.loads((directory / MANIFEST_FILE).read_text())
        self.pages: list[int] = manifest["pages"]

    def _get_page_tuples(self, i, term=None):
        slot = bisect_left(self.pages, i)
        if slot == len(self.pages) or self.pages[slot] != i:
            raise PageError(f"Page {i} was not extracted")
        offset = slot * self.page_size + METADATA_SIZE
        return read_index_page(self.index_file.fileno(), offset, self.page_size, term)


def document_record(document: Document) -> dict:
    return {
        "url": document.url,
        "title": document.title,
        "extract": document.extract,
        "score": document.score,
        "state": document.state,
        "source": document.source,
    }


def candidates(tiny_index: TinyIndex, completer: Completer, queries: Iterable[str]) -> Iterator[dict]:
    """Production's retrieval for each query: what it passes to the ranker."""
    ranker = Ranker(tiny_index, completer)
    for query in queries:
        retrieval = ranker.retrieve(query)
        yield {"query": query, "retriever": "tinyindex", "results": [document_record(page) for page in retrieval.pages]}


def read_queries(path: Path) -> list[str]:
    return [json.loads(line)["query"] for line in path.read_text().splitlines()]


def open_dump(path: str) -> BinaryIO:
    if path == "-":
        return sys.stdin.buffer
    if path.endswith(".zst"):
        return zstandard.ZstdDecompressor().stream_reader(open(path, "rb"))
    return open(path, "rb")


def run():
    parser = ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    extract_parser = commands.add_parser("extract", help="keep the pages the queries read")
    extract_parser.add_argument("dump")
    extract_parser.add_argument("queries", type=Path)
    extract_parser.add_argument("output_dir", type=Path)
    extract_parser.add_argument("--allow-truncated", action="store_true")
    candidates_parser = commands.add_parser("candidates", help="production's retrieval over extracted pages")
    candidates_parser.add_argument("pages_dir", type=Path)
    candidates_parser.add_argument("queries", type=Path)
    candidates_parser.add_argument("output", type=Path)
    args = parser.parse_args()

    queries = read_queries(args.queries)
    if args.command == "extract":
        with open_dump(args.dump) as dump:
            manifest = extract(dump, queries, args.output_dir, args.allow_truncated)
        print(
            f"Kept {len(manifest['pages'])} pages for {manifest['num_keys']} keys; "
            f"{len(manifest['missing'])} missing from the dump",
            file=sys.stderr,
        )
    else:
        with ExtractedPages(args.pages_dir) as tiny_index, open(args.output, "w") as output:
            for line in candidates(tiny_index, Completer(), queries):
                output.write(json.dumps(line) + "\n")


if __name__ == "__main__":
    run()
