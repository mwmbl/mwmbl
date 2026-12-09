"""Per-build page statistics: documents per page, and how many carry no term."""
import json
import sys
from collections import Counter
from pathlib import Path

import zstandard

for build in map(Path, sys.argv[1:]):
    pages = json.loads((build / "pages.json").read_text())["pages"]
    data = (build / "pages.tinysearch").read_bytes()
    stats = Counter()
    for position, _ in enumerate(pages):
        raw = data[4096 + position * 4096 : 4096 + (position + 1) * 4096]
        documents = json.loads(zstandard.ZstdDecompressor().decompressobj().decompress(raw))
        stats["documents"] += len(documents)
        stats["no term"] += sum(1 for d in documents if len(d) < 5 or d[4] is None)
        stats["empty pages"] += not documents
        stats["state set"] += sum(1 for d in documents if len(d) > 5 and d[5] is not None)
    print(build.name, {k: v for k, v in stats.items()}, f"{stats['documents'] / len(pages):.1f}/page")
