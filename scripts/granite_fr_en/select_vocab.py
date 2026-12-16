"""counts.json.gz (count.py) -> keep.json: the word pieces the reduced model keeps.

Kept: the 4 special tokens and <mask>, every piece seen at least twice in the French and
English samples and our catalogs, and every single Latin character (so an unseen word is
still split into letters instead of becoming <unk>).
"""
import gzip
import json
import os
import unicodedata

from huggingface_hub import hf_hub_download

from build import MODEL, REVISION, HERE


def latin_char(piece: str) -> bool:
    piece = piece.replace("▁", "")
    return len(piece) <= 1 and all(
        ord(c) < 0x250 or (unicodedata.category(c)[0] in "PNZS" and ord(c) < 0x2100) for c in piece)


counts = {int(k): v for k, v in json.load(gzip.open(os.path.join(HERE, "counts.json.gz")))["counts"].items()}
vocab = json.load(open(hf_hub_download(MODEL, "tokenizer.json", revision=REVISION)))["model"]["vocab"]
keep = [i for i, (piece, _) in enumerate(vocab)
        if i < 4 or i == len(vocab) - 1 or counts.get(i, 0) >= 2 or latin_char(piece)]
json.dump(keep, open(os.path.join(HERE, "keep.json"), "w"), separators=(",", ":"))
print("kept", len(keep), "of", len(vocab))
