"""Write the corpus for alternatives.py: the 64k benchmark docs first, then MS MARCO documents as filler.

usage: uv run --with tantivy python scripts/index_benchmark/dump_scale_corpus.py OUT MSMARCO_JSONL

MSMARCO_JSONL has one {"title", "url", "extract"} per line, the extract cut to about 160 characters like ours:
  curl -s https://msmarco.z22.web.core.windows.net/msmarcoranking/msmarco-docs.tsv.gz | gunzip \
      | python3 -c 'see README' > msmarco.jsonl

Writes OUT/corpus.jsonl ({"title", "url", "urltext", "extract"} per line; the first OUT/base_docs.txt lines are
the benchmark docs) and OUT/judgments.json, so alternatives.py runs without Django in any Python.
"""

import json
import sys
from urllib.parse import unquote

import index_efficiency as ie

from mwmbl.indexer.index import prepare_url_for_tokenizing

out, msmarco = sys.argv[1], sys.argv[2]
docs, judgments = ie.load()
seen = {d.url for d in docs}
count = 0
with open(f"{out}/corpus.jsonl", "w") as f:

    def write(title, url, extract):
        urltext = prepare_url_for_tokenizing(unquote(url))
        f.write(json.dumps(dict(title=title, url=url, urltext=urltext, extract=extract)) + "\n")

    for d in docs:
        write(d.title, d.url, d.extract)
    for line in open(msmarco):
        d = json.loads(line)
        if d["url"] in seen:
            continue
        seen.add(d["url"])
        write(d["title"], d["url"], d["extract"])
        count += 1
json.dump(judgments, open(f"{out}/judgments.json", "w"))
open(f"{out}/base_docs.txt", "w").write(str(len(docs)))
print(f"{len(docs)} benchmark docs + {count} MS MARCO docs")
