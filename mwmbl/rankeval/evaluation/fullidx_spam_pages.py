"""Terms per page, documents per term, and how many stored titles match the spun
templates of the blog spam farms ("Not known Details About ..."), for each arm.

    uv run python -m mwmbl.rankeval.evaluation.fullidx_spam_pages today idf10
"""

import json
import re
import statistics
import sys
from pathlib import Path

import zstandard

SPAM_TITLE = re.compile(
    r"(not known (details|facts|factual statements) about|the smart trick of|getting my .* to work|simple techniques for|examine this report on|an unbiased view of|the best side of|the basic principles of|details, fiction and|no further a mystery|can be fun for anyone|little known facts about|a simple key for|helping the others realize|tips about|an overview|for dummies|everything about|top latest five|indicators on|5 easy facts about|the single best strategy to use for|facts about .* revealed)",
    re.I,
)


def pages(arm):
    b = Path("devdata/fullidx_eval/builds") / arm
    idx = json.loads((b / "pages.json").read_text())["pages"]
    data = (b / "pages.tinysearch").read_bytes()
    out = []
    for i, _ in enumerate(idx):
        raw = data[4096 + i * 4096 : 4096 + (i + 1) * 4096]
        try:
            out.append(json.loads(zstandard.ZstdDecompressor().decompressobj().decompress(raw)))
        except Exception:
            out.append([])
    return out


for arm in sys.argv[1:]:
    ps = pages(arm)
    docs = sum(len(p) for p in ps)
    terms = [len({d[4] for d in p}) for p in ps if p]
    per = [len(p) / len({d[4] for d in p}) for p in ps if p]
    spam = sum(1 for p in ps for d in p if SPAM_TITLE.search(d[0] or ""))
    print(
        f"{arm}: {docs} docs, mean terms/page {statistics.mean(terms):.1f}, mean docs per term {statistics.mean(per):.2f}, templated-spam titles stored {spam}"
    )
