"""Counts the Granite word pieces used in French and English (step 1, see README.md).

WIKI: a folder with one parquet file per language from the Hugging Face dataset
wikimedia/wikipedia, e.g. 20231101.fr/train-00002-of-00017.parquet and
20231101.en/train-00002-of-00041.parquet (60,000 articles of each are read).
"""

import json
import glob
import gzip
import os
import sys
import collections
import pyarrow.parquet as pq
import pandas as pd
import numpy as np
from transformers import AutoTokenizer

HERE = os.path.dirname(os.path.abspath(__file__))
WIKI = sys.argv[1] if len(sys.argv) > 1 else "wiki"
REPO = os.path.join(HERE, "..", "..")
tok = AutoTokenizer.from_pretrained(
    "ibm-granite/granite-embedding-107m-multilingual", revision="d6cffd338414d6a1c1f5decfad5fec62eebc90d5"
)
cnt = collections.Counter()
texts_heldout = {}
for lg in ("fr", "en"):
    f = glob.glob(f"{WIKI}/20231101.{lg}/*.parquet")[0]
    t = pq.read_table(f, columns=["text"]).column("text").to_pylist()
    rng = np.random.default_rng(1)
    idx = rng.permutation(len(t))
    train = [t[i][:4000] for i in idx[:60000]]
    texts_heldout[lg] = [t[i][:2000] for i in idx[60000:62000]]
    for i in range(0, len(train), 2000):
        for ids in tok(train[i : i + 2000], add_special_tokens=False)["input_ids"]:
            cnt.update(ids)
    print(lg, "articles", len(train), "distinct pieces so far", len(cnt), flush=True)
# our own catalogs
own = []
for f in glob.glob(os.path.join(REPO, "data", "**", "*.csv"), recursive=True):
    try:
        df = pd.read_csv(f, dtype=str, nrows=50000, on_bad_lines="skip")
        for c in df.columns:
            if df[c].astype(str).str.len().mean() > 8:
                own += df[c].dropna().astype(str).tolist()
    except Exception:
        pass
D = json.load(open(os.path.join(HERE, "films.json")))
_heldout_films = [
    " ".join([d[lg]["title"], d[lg]["description"], d[lg]["genres"][0]]) for d in D for lg in ("fr", "en")
]
for i in range(0, len(own), 5000):
    for ids in tok(own[i : i + 5000], add_special_tokens=False)["input_ids"]:
        cnt.update(ids)
print("own catalog strings", len(own), "distinct", len(cnt))
json.dump(
    {"counts": {int(k): v for k, v in cnt.items()}, "heldout": texts_heldout},
    gzip.open(os.path.join(HERE, "counts.json.gz"), "wt"),
)
json.dump(
    {lg: t[:500] for lg, t in texts_heldout.items()}, open(os.path.join(HERE, "heldout.json"), "w"), ensure_ascii=False
)
for th in (1, 2, 3, 5, 10):
    print("seen >=", th, ":", sum(v >= th for v in cnt.values()))
