"""Changing the embedding model: never two models compared, every product recomputed."""
import numpy as np
import torch

import db
import embedding_refresh
import modelData
from exploreData import stopwords_terms

CATALOG = "shoes"


def _fill(http, tenant, n=20):
    for i in range(n):
        r = http.put(f"/items/p{i}", params={"data_product_type": CATALOG}, headers=tenant.secret,
                     json={"title": f"Chaussure {i}", "description": f"Une chaussure de course numéro {i}"})
        assert r.status_code in (200, 201), r.text


def _rows(client_id):
    with db.SessionLocal() as s:
        return s.query(db.ProductModel).filter_by(client_id=client_id).order_by(db.ProductModel.work_id).all()


def _make_old(client_id, rows, model=None):
    with db.SessionLocal() as s:
        for r in rows:
            s.query(db.ProductModel).filter_by(client_id=client_id, work_id=r.work_id).update(
                {"embedding": [1.0] + [0.0] * 383, "embedding_model": model, "updated_at": r.updated_at})
        s.commit()


def test_a_new_product_says_which_model_made_its_embedding(http, tenant):
    _fill(http, tenant, 1)
    assert _rows(tenant.client_id)[0].embedding_model == db.EMBEDDING_MODEL


def test_neighbours_stay_within_one_model(http, tenant):
    _fill(http, tenant, 6)
    rows = _rows(tenant.client_id)
    _make_old(tenant.client_id, rows[:3])
    old, new = {r.work_id for r in rows[:3]}, {r.work_id for r in rows[3:]}
    for group in (old, new):
        anchor = min(group)
        found = {n["work_id"] for n in db.find_similar_by_embedding(tenant.client_id, CATALOG, anchor, count=10)}
        assert found == group - {anchor}


def test_every_old_embedding_is_recomputed_and_the_product_keeps_its_date(http, tenant):
    _fill(http, tenant)
    before = _rows(tenant.client_id)
    _make_old(tenant.client_id, before)
    assert embedding_refresh.refresh_all(pause_s=0) >= 1
    after = _rows(tenant.client_id)
    assert {r.embedding_model for r in after} == {db.EMBEDDING_MODEL}
    assert [r.updated_at for r in after] == [r.updated_at for r in before]
    for a, b in zip(after, before):
        assert np.allclose(a.embedding, b.embedding, atol=1e-5)
    assert embedding_refresh.refresh_all(pause_s=0) == 0


def test_a_product_written_meanwhile_is_left_alone(http, tenant, monkeypatch):
    _fill(http, tenant, 1)
    _make_old(tenant.client_id, _rows(tenant.client_id))
    real = modelData.compute_embeddings

    def slow(texts):
        http.put("/items/p0", params={"data_product_type": CATALOG}, headers=tenant.secret,
                 json={"title": "Botte", "description": "Neuve"})
        return real(texts)

    monkeypatch.setattr(modelData, "compute_embeddings", slow)
    embedding_refresh.refresh_batch(tenant.client_id, CATALOG, -1)
    row = _rows(tenant.client_id)[0]
    assert row.title == "Botte"
    assert np.allclose(row.embedding, real(["Botte Neuve"])[0], atol=1e-5)


def test_the_common_words_of_both_languages_are_left_out():
    assert {"the", "and", "le", "pour", "avec"} <= set(stopwords_terms)


def test_the_text_model_is_the_reduced_granite_at_256_tokens():
    """French and English word pieces only (scripts/granite_fr_en), texts cut at 256 tokens
    (memory of the 2 GB droplet), French and English words split into real pieces."""
    model = modelData._get_cached_sentence_transformer()
    assert model.max_seq_length == db.EMBEDDING_MAX_TOKENS == 256
    assert model[0].auto_model.config.vocab_size == 57551
    assert all(p.dtype == torch.float32 for p in model.parameters())
    tokenizer = model.tokenizer
    for text in ("Chaussure de running légère pour la route", "Lightweight road running shoe"):
        assert tokenizer.unk_token_id not in tokenizer(text)["input_ids"]

    texts = ["Chaussure de running légère pour route", "Lightweight road running shoe", "Roman policier à Paris"]
    vectors = model.encode(texts, normalize_embeddings=True)  # compute_embeddings is faked in conftest
    assert vectors.shape == (3, db.EMBEDDING_DIM)
    similarity = vectors @ vectors.T
    # Same meaning across languages closer than an unrelated text.
    assert similarity[0, 1] > similarity[0, 2]
    long_text = " ".join(["mot"] * 2000)
    assert len(tokenizer(long_text, truncation=True, max_length=model.max_seq_length)["input_ids"]) == 256
