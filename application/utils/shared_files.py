"""The files every process of the API needs and that one of them wrote: a trained model, the CSV
uploaded for a data source. Kept in PostgreSQL (stored_files); the local disk stays where they are
read from, and a process that misses one takes it from there, once.

Only with a Redis configured (shared_store.py), which is what several processes share: without it
the API is one process, and its disk is enough.
"""
from __future__ import annotations

import hashlib
import logging
import os
import secrets
import threading
import time
from typing import Optional

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert

import shared_store
from db import ModelVersionModel, SessionLocal, StoredFileModel, utcnow

MODEL, UPLOAD = "model", "upload"
KEPT_MODELS = 2  # per catalog: the one in production and the one before it
MISSING_SECONDS = 60.0  # a file nobody has is not asked for again at every call

logger = logging.getLogger(__name__)
_missing: dict[tuple[str, int], float] = {}


def share(kind: str, ref_id: int, client_id: int, path: str) -> bool:
    """Makes this file available to the other processes. A failure is logged, never raised: the
    file is on this disk, where it serves."""
    if not shared_store.configured():
        return False
    try:
        with open(path, "rb") as handle:
            content = handle.read()
        row = {"client_id": client_id, "digest": hashlib.sha256(content).hexdigest(), "content": content, "created_at": utcnow()}
        with SessionLocal() as session:
            session.execute(pg_insert(StoredFileModel).values(kind=kind, ref_id=ref_id, **row)
                            .on_conflict_do_update(index_elements=["kind", "ref_id"], set_=row))
            session.commit()
        return True
    except Exception:  # noqa: BLE001
        logger.exception("The file %s %s is on this server only", kind, ref_id)
        return False


def _write(path: str, content: bytes) -> None:
    """Whole or not at all: another thread may read the same path."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    partial = f"{path}.{secrets.token_hex(4)}.part"
    try:
        with open(partial, "wb") as handle:
            handle.write(content)
        os.replace(partial, path)
    finally:
        if os.path.exists(partial):
            os.unlink(partial)


def _take(kind: str, ref_id: int, path: str, unless: Optional[str] = None) -> bool:
    """Writes the shared copy at `path`, except when its digest is `unless`. True when it exists."""
    with SessionLocal() as session:
        stored = session.query(StoredFileModel.digest).filter_by(kind=kind, ref_id=ref_id).first()
        if stored is None:
            return False
        if stored.digest != unless:
            content = session.query(StoredFileModel.content).filter_by(kind=kind, ref_id=ref_id).scalar()
            if content is None:
                return False
            _write(path, content)
        return True


def available(kind: str, ref_id: int, path: str) -> bool:
    """Is a file that never changes (a trained model) on this disk? Taken from the shared copy when
    it is not."""
    if os.path.exists(path):
        return True
    if not shared_store.configured() or time.monotonic() - _missing.get((kind, ref_id), float("-inf")) < MISSING_SECONDS:
        return False
    try:
        found = _take(kind, ref_id, path)
    except Exception:  # noqa: BLE001 - served without it, asked for again in a minute
        logger.exception("The file %s %s could not be fetched", kind, ref_id)
        found = False
    if not found:
        _missing[(kind, ref_id)] = time.monotonic()
    return found


def refresh(kind: str, ref_id: int, path: str) -> None:
    """Brings a file that may have been replaced (an upload) up to date on this disk."""
    if not shared_store.configured():
        return
    here = None
    if os.path.exists(path):
        with open(path, "rb") as handle:
            here = hashlib.sha256(handle.read()).hexdigest()
    _take(kind, ref_id, path, unless=here)


def prune_models(client_id: int, product_type: str) -> None:
    """Keeps the last KEPT_MODELS shared models of a catalog."""
    if not shared_store.configured():
        return
    with SessionLocal() as session:
        session.execute(text("""
            DELETE FROM stored_files WHERE kind = :kind AND ref_id IN (
                SELECT f.ref_id FROM stored_files f JOIN model_versions v ON v.id = f.ref_id
                 WHERE f.kind = :kind AND v.client_id = :client AND v.product_type = :catalog
                 ORDER BY f.ref_id DESC OFFSET :kept)
        """), {"kind": MODEL, "client": client_id, "catalog": product_type, "kept": KEPT_MODELS})
        session.commit()


def share_active_models() -> int:
    """The models in production trained before they were shared, that only this disk has."""
    if not shared_store.configured():
        return 0
    with SessionLocal() as session:
        rows = (
            session.query(ModelVersionModel.id, ModelVersionModel.client_id, ModelVersionModel.file_path)
            .outerjoin(StoredFileModel, (StoredFileModel.kind == MODEL) & (StoredFileModel.ref_id == ModelVersionModel.id))
            .filter(ModelVersionModel.is_active.is_(True), StoredFileModel.ref_id.is_(None)).all()
        )
    return sum(share(MODEL, row.id, row.client_id, row.file_path) for row in rows if os.path.exists(row.file_path))


def start() -> Optional[threading.Thread]:
    if not shared_store.configured():
        return None

    def work() -> None:
        try:
            count = share_active_models()
            if count:
                logger.info("%d model(s) in production made available to every server", count)
        except Exception:
            logger.exception("The models in production are not all shared - the next start goes on")

    thread = threading.Thread(target=work, name="share-models", daemon=True)
    thread.start()
    return thread
