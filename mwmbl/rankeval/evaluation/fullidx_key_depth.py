"""How many documents each build files under the keys the queries read."""
import json
import sys
from collections import Counter
from pathlib import Path

import zstandard

keys = json.loads(Path("devdata/fullidx_eval/pages-849k.json").read_text())["keys"]
idf_head = set(json.loads(Path("devdata/fullidx_eval/scan-849/scan.json").read_text())["thresholds"])
for build in map(Path, sys.argv[1:]):
    pages = json.loads((build / "pages.json").read_text())["pages"]
    data = (build / "pages.tinysearch").read_bytes()
    totals = Counter()
    for position, page in enumerate(pages):
        raw = data[4096 + position * 4096 : 4096 + (position + 1) * 4096]
        documents = json.loads(zstandard.ZstdDecompressor().decompressobj().decompress(raw))
        terms = Counter(d[4] for d in documents)
        for key in keys.get(str(page), []):
            kind = "head" if key in idf_head else "tail"
            totals[f"{kind} keys"] += 1
            totals[f"{kind} docs"] += terms[key]
        totals["docs under no key"] += sum(n for t, n in terms.items() if t not in keys.get(str(page), []))
    print(build.name, dict(totals))
