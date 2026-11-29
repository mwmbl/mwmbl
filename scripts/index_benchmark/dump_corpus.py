"""Write the benchmark corpus as OUT/corpus.jsonl ([title, url, extract] per line) for doc2query_generate.py.

usage: uv run --with tantivy python scripts/index_benchmark/dump_corpus.py OUT
"""

import json
import sys

import index_efficiency as ie

OUT = sys.argv[1]
docs, _ = ie.load()
with open(f"{OUT}/corpus.jsonl", "w") as f:
    for d in docs:
        f.write(json.dumps([d.title, d.url, d.extract]) + "\n")
print(len(docs))
