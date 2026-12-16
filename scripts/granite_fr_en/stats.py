import json
import unicodedata
import numpy as np
from transformers import AutoTokenizer

tok = AutoTokenizer.from_pretrained(
    "ibm-granite/granite-embedding-107m-multilingual", revision="d6cffd338414d6a1c1f5decfad5fec62eebc90d5"
)
import os

D = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "films.json")))
for lg in ("fr", "en"):
    L = [len(tok(" ".join([d[lg]["title"], d[lg]["description"], d[lg]["genres"][0]]))["input_ids"]) for d in D]
    print(
        lg,
        "tokens par film: médiane",
        int(np.median(L)),
        "p95",
        int(np.percentile(L, 95)),
        "max",
        max(L),
        " >128:",
        sum(n > 128 for n in L),
    )
v = tok.get_vocab()


def latin(p):
    p = p.replace("▁", "")
    return all(ord(c) < 0x250 or unicodedata.category(c)[0] in "PNZS" and ord(c) < 0x2100 for c in p)


print("vocab", len(v), "latin-script", sum(latin(p) for p in v))
print(type(tok.backend_tokenizer.model).__name__)
