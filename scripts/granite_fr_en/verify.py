import json
import os
import sys
import numpy as np
from sentence_transformers import SentenceTransformer

M = "ibm-granite/granite-embedding-107m-multilingual"
R = "d6cffd338414d6a1c1f5decfad5fec62eebc90d5"
full = SentenceTransformer(M, revision=R, device="cpu")
small = SentenceTransformer(sys.argv[1], device="cpu")
# Same length as the full model: only the vocabulary is compared (the API cuts at 256 tokens).
small.max_seq_length = full.max_seq_length
HERE = os.path.dirname(os.path.abspath(__file__))
D = json.load(open(os.path.join(HERE, "films.json")))
H = json.load(open(os.path.join(HERE, "heldout.json")))
sets = {
    "films fr": [" ".join([d["fr"]["title"], d["fr"]["description"], d["fr"]["genres"][0]]) for d in D],
    "films en": [" ".join([d["en"]["title"], d["en"]["description"], d["en"]["genres"][0]]) for d in D],
    "wiki fr (non vus)": H["fr"][:500],
    "wiki en (non vus)": H["en"][:500],
}
for name, T in sets.items():
    a = full.tokenizer(T, add_special_tokens=False)["input_ids"]
    b = small.tokenizer(T, add_special_tokens=False)["input_ids"]
    va = full[0].tokenizer.convert_ids_to_tokens
    vb = small[0].tokenizer.convert_ids_to_tokens
    same = np.mean([va(x) == vb(y) for x, y in zip(a, b)])
    E1 = full.encode(T, normalize_embeddings=True, batch_size=16)
    E2 = small.encode(T, normalize_embeddings=True, batch_size=16)
    c = (E1 * E2).sum(1)
    print(
        f"{name:20s} découpage identique {same * 100:5.1f} %   similarité vecteurs min {c.min():.4f} moyenne {c.mean():.5f}",
        flush=True,
    )
