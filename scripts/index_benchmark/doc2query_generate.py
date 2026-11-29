"""Generate 5 doc2query queries per corpus doc with msmarco-t5-small (~8 docs/s on 4 CPUs).
Resumable: rerun to continue where it stopped.

Needs torch and transformers, which clash with the project venv, so run it in its own:
  uv venv /tmp/d2qenv && VIRTUAL_ENV=/tmp/d2qenv uv pip install torch --index-url https://download.pytorch.org/whl/cpu
  VIRTUAL_ENV=/tmp/d2qenv uv pip install transformers sentencepiece
  /tmp/d2qenv/bin/python -I scripts/index_benchmark/doc2query_generate.py OUT/corpus.jsonl OUT/d2q.jsonl
"""

import json
import os
import sys

import torch
from transformers import AutoModelForSeq2SeqLM, AutoTokenizer

torch.set_num_threads(3)
torch.manual_seed(0)
corpus, out = sys.argv[1], sys.argv[2]
name = "doc2query/msmarco-t5-small-v1"
tok = AutoTokenizer.from_pretrained(name)
model = AutoModelForSeq2SeqLM.from_pretrained(name).eval()
docs = [json.loads(line) for line in open(corpus)]
done = {json.loads(line)["url"] for line in open(out)} if os.path.exists(out) else set()
todo = [d for d in docs if d[1] not in done]
N = 5
with open(out, "a") as f, torch.inference_mode():
    for i in range(0, len(todo), 64):
        batch = todo[i : i + 64]
        enc = tok(
            [f"{t}. {u}. {e}" for t, u, e in batch], return_tensors="pt", truncation=True, max_length=64, padding=True
        )
        gen = tok.batch_decode(
            model.generate(**enc, max_new_tokens=16, do_sample=True, top_k=10, num_return_sequences=N),
            skip_special_tokens=True,
        )
        for j, d in enumerate(batch):
            f.write(json.dumps({"url": d[1], "queries": gen[j * N : (j + 1) * N]}) + "\n")
        f.flush()
        print(len(done) + i + len(batch), flush=True)
