"""Recomputes the embeddings made by an earlier model (db.EMBEDDING_MODEL changed), in the
background when the API starts. Safe to interrupt: each batch is saved, the next start goes on.

Until a catalog is done, its neighbours are searched among the products of one same model
(db.find_similar_by_embedding), and TF-IDF still covers the whole catalog.
"""
import logging
import threading
import time

from sqlalchemy import func

import modelData
import rec_cache
from db import EMBEDDING_MODEL, ProductModel, SessionLocal, catalog_written, one_process_at_a_time

logger = logging.getLogger(__name__)

BATCH_SIZE = 16
# Between two batches: the API answers from the same process, on two small CPUs.
PAUSE_S = 0.5
_LOCK_KEY = 7_270_150_092


def _stale():
    return ProductModel.embedding.isnot(None) & ProductModel.embedding_model.is_distinct_from(EMBEDDING_MODEL)


def refresh_batch(client_id: int, product_type: str, after: int, limit: int = BATCH_SIZE) -> int | None:
    """One batch after this work_id; returns the last work_id seen, None when nothing is left."""
    with SessionLocal() as session:
        rows = (
            session.query(
                ProductModel.work_id, ProductModel.title, ProductModel.description,
                ProductModel.genre_1, ProductModel.updated_at,
            )
            .filter(ProductModel.client_id == client_id, ProductModel.product_type == product_type,
                    ProductModel.work_id > after, _stale())
            .order_by(ProductModel.work_id).limit(limit).all()
        )
    if not rows:
        return None
    vectors = modelData.compute_embeddings([" ".join(filter(None, [r.title, r.description, r.genre_1])) for r in rows])
    with SessionLocal() as session:
        for row, vector in zip(rows, vectors):
            # A product written meanwhile has its own new embedding: left alone. updated_at is
            # kept, the product itself didn't change.
            session.query(ProductModel).filter(
                ProductModel.client_id == client_id, ProductModel.product_type == product_type,
                ProductModel.work_id == row.work_id, ProductModel.updated_at == row.updated_at,
            ).update(
                {"embedding": vector, "embedding_model": EMBEDDING_MODEL, "updated_at": ProductModel.updated_at},
                synchronize_session=False,
            )
        session.commit()
    return rows[-1].work_id


def refresh_all(pause_s: float = PAUSE_S) -> int:
    """Every catalog, the smallest first. Returns the number of catalogs gone through."""
    with SessionLocal() as session:
        catalogs = (
            session.query(ProductModel.client_id, ProductModel.product_type)
            .filter(_stale()).group_by(ProductModel.client_id, ProductModel.product_type)
            .order_by(func.count()).all()
        )
    for client_id, product_type in catalogs:
        last: int | None = -1
        while last is not None:
            last = refresh_batch(client_id, product_type, last)
            time.sleep(pause_s)
        catalog_written(client_id, product_type)
        rec_cache.bump_catalog(client_id, product_type)
    if catalogs:
        logger.info("Embeddings recomputed with %s: %d catalog(s)", EMBEDDING_MODEL, len(catalogs))
    return len(catalogs)


def start() -> threading.Thread:
    def work() -> None:
        try:
            with one_process_at_a_time(_LOCK_KEY) as ours:
                if ours:
                    refresh_all()
        except Exception:
            logger.exception("Embeddings not all recomputed - the next start goes on")

    thread = threading.Thread(target=work, name="embedding-refresh", daemon=True)
    thread.start()
    return thread
