"""Compare two builds page by page: how many stored URLs they share."""
import json
import sys
from pathlib import Path

import zstandard

METADATA_BYTES = 4096
PAGE_SIZE = 4096


def urls_by_page(build: Path) -> dict[int, set[str]]:
    pages = json.loads((build / "pages.json").read_text())["pages"]
    data = (build / "pages.tinysearch").read_bytes()
    decompressor = zstandard.ZstdDecompressor()
    result = {}
    for position, page in enumerate(pages):
        raw = data[METADATA_BYTES + position * PAGE_SIZE : METADATA_BYTES + (position + 1) * PAGE_SIZE]
        documents = json.loads(decompressor.decompressobj().decompress(raw))
        result[page] = {document[1] for document in documents}
    return result


first, second = (urls_by_page(Path(path)) for path in sys.argv[1:3])
shared = sum(len(first[page] & second[page]) for page in first)
total_first = sum(map(len, first.values()))
total_second = sum(map(len, second.values()))
differing = sum(first[page] != second[page] for page in first)
print(f"{total_first} vs {total_second} stored, {shared} shared, {differing} of {len(first)} pages differ")
