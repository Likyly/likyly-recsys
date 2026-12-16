import sys
import json
import time
import resource
import gc
import torch

torch.set_num_threads(2)
from sentence_transformers import SentenceTransformer

name, path, L, half = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4] == "1"
import os

H = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "heldout.json")))
T = H["fr"][:128] + H["en"][:128]  # long texts, ~2000 chars
def mb():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1e6  # bytes on macOS
import psutil

p = psutil.Process()
base = p.memory_info().rss / 1e6
kw = {"model_kwargs": {"torch_dtype": torch.bfloat16}} if half else {}
m = SentenceTransformer(path, device="cpu", **kw)
if half:
    am = m[0].auto_model
    for n_, mod in am.named_children():
        if n_ != "embeddings":
            mod.float()
    for n_, mod in am.embeddings.named_children():
        if n_ != "word_embeddings":
            mod.float()

    class HV(torch.nn.Module):
        def __init__(s, e):
            super().__init__()
            s.padding_idx = e.padding_idx
            s.weight = e.weight

        def forward(s, i):
            return torch.nn.functional.embedding(i, s.weight, s.padding_idx).float()

    am.embeddings.word_embeddings = HV(am.embeddings.word_embeddings)
m.max_seq_length = L
gc.collect()
rest = p.memory_info().rss / 1e6 - base
t = time.time()
m.encode(T, batch_size=32)
dt = (time.time() - t) / len(T) * 1000
print(f"{name:34s} au repos {rest:5.0f} Mo   pic pendant le calcul {mb() - base:5.0f} Mo   {dt:5.1f} ms/texte long")
