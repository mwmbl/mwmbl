"""Where the bytes go in a built TinyIndex: page fill, copies per doc, field shares, and what
per-page zstd at other levels or with a trained dictionary would save.

usage: uv run python scripts/index_benchmark/page_bytes.py OUT/mwmbl-speed.tinysearch
"""

import json
import os
import random
import sys
from collections import Counter

import zstandard

P = sys.argv[1]
PAGE = 4096
f = open(P, "rb")
f.seek(4096)
n = (os.path.getsize(P) - 4096) // PAGE
frames, pages = [], []
d = zstandard.ZstdDecompressor()
for i in range(n):
    raw = f.read(PAGE).rstrip(b"\0")
    if not raw:
        continue
    frames.append(raw)
    pages.append(json.loads(d.decompress(raw)))
used = sum(map(len, frames))
copies = sum(map(len, pages))
urls = {doc[1] for p in pages for doc in p}
print(
    f"pages {n}, non-empty {len(pages)} ({len(pages) / n:.0%}), bytes used {used / 2**20:.1f} MB of {n * PAGE / 2**20:.0f} MB ({used / (n * PAGE):.0%})"
)
fill = sorted(len(fr) / PAGE for fr in frames)
print(
    f"fill of non-empty pages: p10 {fill[len(fill) // 10]:.0%} p50 {fill[len(fill) // 2]:.0%} p90 {fill[9 * len(fill) // 10]:.0%}"
)
print(
    f"doc copies {copies}, unique docs {len(urls)}, copies/doc {copies / len(urls):.1f}, compressed bytes/copy {used / copies:.0f}"
)
# field share of raw JSON
fields = Counter()
for p in pages:
    for doc in p:
        for k, v in zip(["title", "url", "extract", "score", "term", "state"], doc):
            fields[k] += len(json.dumps(v))
tot = sum(fields.values())
print("raw JSON share:", {k: f"{v / tot:.0%}" for k, v in fields.items()})
# compression alternatives on the same page contents
sample = random.Random(0).sample(pages, 3000)
blobs = [json.dumps(p, separators=(",", ":")).encode() for p in sample]


def measure(c):
    return sum(len(c.compress(b)) for b in blobs)


base = sum(len(fr) for fr in random.Random(0).sample(frames, 3000))
for lvl in (3, 19):
    print(f"zstd-{lvl} per page: {measure(zstandard.ZstdCompressor(level=lvl)) / base:.2f}x current")
train = [json.dumps(p, separators=(",", ":")).encode() for p in random.Random(1).sample(pages, 5000)]
for size in (32_768, 112_640):
    dic = zstandard.train_dictionary(size, train)
    print(
        f"zstd-19 + {size // 1024} KB trained dict: {measure(zstandard.ZstdCompressor(level=19, dict_data=dic)) / base:.2f}x current"
    )
nox = [json.dumps([[x[0], x[1], x[4]] for x in p], separators=(",", ":")).encode() for p in sample]
print(
    f"drop extract (title,url,term only), zstd-19: {sum(len(zstandard.ZstdCompressor(level=19).compress(b)) for b in nox) / base:.2f}x current"
)
