"""How full each arm's pages are, and how many stored documents are filed under a term the
term model rejects (probability below 0.2) or under an evaluation query's term.

    uv run python -m mwmbl.rankeval.evaluation.fullidx_page_fullness idf10 model10-0.2
"""

import json
import statistics
import subprocess
import sys
from pathlib import Path

import numpy as np
import zstandard

from mwmbl.rankeval.evaluation.old_index_pages import read_queries
from mwmbl.tokenizer import get_bigrams, tokenize

W = Path("devdata/fullidx_eval")
model = json.load(open(W / "term-model.json"))


def probs(terms):
    out = subprocess.run(
        ["rust/index_server/target/release/fullidx_eval", "term-features"],
        input="".join(t + "\n" for t in terms),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\n")[:-1]
    return {
        t: 1 / (1 + np.exp(-(model["bias"] + sum(model["weights"].get(f, 0) for f in line.split("\t")))))
        for t, line in zip(terms, out)
    }


qterms = set()
for q in read_queries(W / "from-tmp-5f53b2ff/eval/queries.jsonl"):
    toks = tokenize(q)
    qterms |= set(toks) | set(get_bigrams(len(toks), toks))


def load(arm):
    b = W / "builds" / arm
    idx = json.loads((b / "pages.json").read_text())["pages"]
    data = (b / "pages.tinysearch").read_bytes()
    out = {}
    for i, p in enumerate(idx):
        raw = data[4096 + i * 4096 : 4096 + (i + 1) * 4096]
        d = zstandard.ZstdDecompressor().decompressobj()
        docs = json.loads(d.decompress(raw))
        out[p] = (4096 - len(d.unused_data), docs)
    return out


for arm in sys.argv[1:]:
    pages = load(arm)
    terms = sorted({d[4] for _, docs in pages.values() for d in docs})
    pr = probs(terms)
    used = [u for u, _ in pages.values()]
    full = [p for p, (u, _) in pages.items() if u > 4096 - 150]
    junk = sum(1 for _, docs in pages.values() for d in docs if pr[d[4]] < 0.2)
    total = sum(len(docs) for _, docs in pages.values())
    junk_full = sum(1 for p in full for d in pages[p][1] if pr[d[4]] < 0.2)
    total_full = sum(len(pages[p][1]) for p in full)
    q = [sum(1 for d in docs if d[4] in qterms) for _, docs in pages.values()]
    print(
        f"{arm}: pages within 150 bytes of full {len(full)}/{len(pages)}, median used {statistics.median(used)}, "
        f"junk-term docs {junk}/{total} ({junk / total:.1%}), on full pages {junk_full}/{total_full} ({junk_full / max(total_full, 1):.1%}), "
        f"docs filed under a query term {sum(q)}"
    )
