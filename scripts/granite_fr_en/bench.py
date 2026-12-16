import json
import sys
import time
import numpy as np
import torch
from sentence_transformers import SentenceTransformer
from sklearn.feature_extraction.text import TfidfVectorizer

torch.set_num_threads(2)
D = json.load(open(sys.argv[1]))
n = len(D)
ids = [d["id"] for d in D]
pos = {i: k for k, i in enumerate(ids)}
from collections import Counter

df = Counter(k for d in D for k in set(d["kw"]))
R = np.zeros((n, n))
K = np.zeros((n, n))
G = np.zeros((n, n))
for a, d in enumerate(D):
    for r in d["rec"]:
        if r in pos and pos[r] != a:
            R[a, pos[r]] = 1
    for b, e in enumerate(D):
        if a != b:
            K[a, b] = sum(np.log(n / df[k]) for k in set(d["kw"]) & set(e["kw"]))
            A, B = set(d["en"]["genres"]), set(e["en"]["genres"])
            G[a, b] = len(A & B) / len(A | B)
disc = 1 / np.log2(np.arange(2, 12))


def nd(S, T):
    S = S.copy()
    np.fill_diagonal(S, -9)
    o = np.argsort(-S, 1)[:, :10]
    v = []
    for a in range(n):
        if T[a].max() <= 0:
            v.append(np.nan)
            continue
        v.append((T[a][o[a]] * disc).sum() / (np.sort(T[a])[::-1][:10] * disc).sum())
    return np.array(v)


M = [
    ("MiniLM actuel (128)", "sentence-transformers/all-MiniLM-L12-v2", None),
    ("Granite complet (512)", "ibm-granite/granite-embedding-107m-multilingual", None),
    ("Granite réduit (512)", sys.argv[2], 512),
    ("Granite réduit (256)", sys.argv[2], 256),
    ("Granite réduit (128)", sys.argv[2], 128),
]
def norm(S):
    return (S - S.min(1, keepdims=True)) / (np.ptp(S, axis=1).reshape(-1, 1) + 1e-9)
base = {}
rng = np.random.default_rng(0)
for lg in ("fr", "en"):
    T = [" ".join([d[lg]["title"], d[lg]["description"], d[lg]["genres"][0]]) for d in D]
    tf = TfidfVectorizer().fit_transform(T)
    tf = (tf @ tf.T).toarray()
    t0 = tf.copy()
    np.fill_diagonal(t0, 0)
    print(f"\n== {lg}  nDCG@10: recommandations TMDB | mots-clés | genres ; puis mélange 50/50 avec TF-IDF")
    print("TF-IDF seul".ljust(28), *[f"{np.nanmean(nd(tf, X)):.3f}" for X in (R, K, G)])
    for name, m, L in M:
        mod = SentenceTransformer(m, device="cpu")
        if L:
            mod.max_seq_length = L
        t = time.time()
        E = mod.encode(T, normalize_embeddings=True, batch_size=16)
        dt = (time.time() - t) / n * 1000
        S = E @ E.T
        s0 = S.copy()
        np.fill_diagonal(s0, s0.min())
        B = 0.5 * norm(t0) + 0.5 * norm(s0)
        raw = [nd(S, X) for X in (R, K, G)]
        bl = [nd(B, X) for X in (R, K, G)]
        line = " ".join(f"{np.nanmean(x):.3f}" for x in raw) + "  |  " + " ".join(f"{np.nanmean(x):.3f}" for x in bl)
        if m == M[0][1]:
            base[lg] = (raw, bl)
        else:
            cis = []
            for x, y in zip(bl, base[lg][1]):
                d = x - y
                d = d[~np.isnan(d)]
                bs = [rng.choice(d, len(d)).mean() for _ in range(2000)]
                cis.append(f"{d.mean():+.3f}[{np.percentile(bs, 2.5):+.3f},{np.percentile(bs, 97.5):+.3f}]")
            line += "  diff mélange " + " ".join(cis)
        print(
            name.ljust(28),
            line,
            f" {dt:.0f} ms/fiche  dim {E.shape[1]} {sum(q.numel() for q in mod.parameters()) / 1e6:.0f}M",
            flush=True,
        )
