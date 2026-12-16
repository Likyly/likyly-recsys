# Reduced Granite text model (French + English)

The API's text model (`application/utils/db.py`, `EMBEDDING_MODEL`) is
[granite-embedding-107m-multilingual](https://huggingface.co/ibm-granite/granite-embedding-107m-multilingual)
(Apache 2.0, revision `d6cffd33`) with only its French and English word pieces kept.

- 57,551 word pieces of 250,002; the layers are untouched. 129 MB, as many weights as all-MiniLM-L12-v2 (33 M).
- Vectors match the full model at cosine 0.9999 on average. Films are split into the same pieces: 100 % in English, 98.7 % in French.
- Measured on 384 films (2026-12-16), with the TF-IDF blend: French about +11 to +12 % over MiniLM, English about the same. Same as the full model at 512 and 256 tokens.
- Peak memory while encoding long texts (batch 32, 2 threads):

  | Model | Peak | Time per long text |
  |---|---|---|
  | MiniLM | 296 MB | 10 ms |
  | full Granite, 512 tokens | 902 MB | 30 ms |
  | **reduced Granite, 256 tokens (used)** | **404 MB** | **9.5 ms** |
  | reduced Granite, 128 tokens | 286 MB | 4 ms |

  The full model froze the 2 GB droplet on 2026-12-15.

  Measured on a Mac. In the API image (Linux, the production library versions, 2026-12-16), on the same long texts:
  - batch 16 (the API's batch): reduced Granite +335 MB, MiniLM +270 MB;
  - batch 32: reduced Granite +461 MB, MiniLM +281 MB.

  The vectors are identical to the Mac build. The model is float32: transformers 5 would otherwise keep the checkpoint's bfloat16, which is slower on the droplet's CPU.

## Building the model

The Dockerfile runs `build.py` at every image build. To build it locally (needed before running the API outside Docker):

```sh
python scripts/granite_fr_en/build.py        # -> embedding-models/granite-fr-en (gitignored)
```

## Redoing the selection

1. **Count the pieces.** `count.py WIKI` counts the pieces in 60,000 French and 60,000 English Wikipedia articles, plus the CSV files in `data/`. It writes `counts.json.gz` and `heldout.json`.
   - `WIKI` holds `20231101.fr/train-00002-of-00017.parquet` and `20231101.en/train-00002-of-00041.parquet`.
   - Both files come from the Hugging Face dataset `wikimedia/wikipedia`.
2. **Choose the pieces to keep.** `select_vocab.py` writes `keep.json`. It keeps:
   - the special tokens;
   - every piece seen at least twice;
   - every single Latin character.
3. **Build the model.** `build.py [OUT]` builds it.
4. **Check it.** All of these take the reduced model's folder as their argument.
   - `verify.py MODEL_DIR` checks tokenization and vectors against the full model.
   - `bench.py films.json MODEL_DIR` gives nDCG@10 on the 384 films (French and English, against MiniLM and the full model).
   - `peak.py NAME MODEL_DIR TOKENS 0` gives the memory peak.
   - `stats.py` gives the token lengths of the films.

`films.json` holds 384 TMDB films with their French and English texts, keywords and TMDB recommendations.
