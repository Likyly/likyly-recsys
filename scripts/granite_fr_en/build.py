"""Builds the reduced Granite text model (French + English) that the API uses.

granite-embedding-107m-multilingual knows 250,002 word pieces in about a hundred languages;
96 M of its 106 M weights are that vocabulary. Only the pieces listed in keep.json are kept
(57,551: seen at least twice in French and English Wikipedia samples and our catalogs, plus
the single Latin characters - select_vocab.py). The layers are untouched, so the vectors are
the full model's (cosine 0.9999 on average - verify.py). 129 MB instead of 430, the same
weight count as all-MiniLM-L12-v2.

Run by the Dockerfile:  python build.py /srv/embedding-models/granite-fr-en
Locally:                python build.py ../../embedding-models/granite-fr-en
"""
import json
import os
import sys

import torch
from huggingface_hub import hf_hub_download
from sentence_transformers import SentenceTransformer

MODEL = "ibm-granite/granite-embedding-107m-multilingual"
REVISION = "d6cffd338414d6a1c1f5decfad5fec62eebc90d5"
MAX_TOKENS = 256  # the API sets it too (db.EMBEDDING_MAX_TOKENS)
HERE = os.path.dirname(os.path.abspath(__file__))


def build(out: str) -> None:
    keep = json.load(open(os.path.join(HERE, "keep.json")))
    new_of = {old: new for new, old in enumerate(keep)}

    tok = json.load(open(hf_hub_download(MODEL, "tokenizer.json", revision=REVISION)))
    vocab = tok["model"]["vocab"]
    assert len(vocab) == 250002 and keep[-1] == len(vocab) - 1, "not the expected Granite vocabulary"
    tok["model"]["vocab"] = [vocab[i] for i in keep]
    tok["model"]["unk_id"] = new_of[3]
    for added in tok["added_tokens"]:
        added["id"] = new_of[added["id"]]
    for special in tok["post_processor"].get("special_tokens", {}).values():
        special["ids"] = [new_of[i] for i in special["ids"]]

    # float32 as measured: transformers 5 would keep the checkpoint's bfloat16, slower on a
    # CPU without bfloat16 instructions (the droplet's).
    st = SentenceTransformer(MODEL, revision=REVISION, device="cpu").float()
    transformer = st[0].auto_model
    weights = transformer.embeddings.word_embeddings.weight.detach()[keep].clone()
    transformer.embeddings.word_embeddings = torch.nn.Embedding.from_pretrained(
        weights, freeze=True, padding_idx=new_of[1])
    transformer.config.vocab_size = len(keep)
    st.max_seq_length = MAX_TOKENS
    st.save(out)
    with open(os.path.join(out, "tokenizer.json"), "w") as f:
        json.dump(tok, f, ensure_ascii=False)
    # The slow tokenizer's file would still hold the 250,002 pieces.
    for name in ("sentencepiece.bpe.model", "README.md"):
        path = os.path.join(out, name)
        if os.path.exists(path):
            os.remove(path)

    check = SentenceTransformer(out, device="cpu")
    ids = check.tokenizer("Chaussure de running légère", add_special_tokens=True)["input_ids"]
    assert max(ids) < len(keep) and check.max_seq_length == MAX_TOKENS
    assert all(p.dtype == torch.float32 for p in check.parameters())
    print(f"{out}: {len(keep)} word pieces of {len(vocab)}, max {MAX_TOKENS} tokens")


if __name__ == "__main__":
    build(sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "..", "..", "embedding-models", "granite-fr-en"))
