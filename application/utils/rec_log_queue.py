"""The trace of every recommendation served (db.RecommendationModel) goes to PostgreSQL in
groups, through Redis (write_queue.py), instead of one INSERT per call: a busy store sends a
recommendation call per page view, and each INSERT held a worker of the API about 15 ms.

The trace keeps the time of the call (created_at), not of the write. Nothing reads a trace in
the second that follows: events carry the recommendation_id themselves, and the traces only
feed analytics and the integration checks. Without Redis a trace is written at once.
"""
from __future__ import annotations

import os
import threading
from datetime import datetime, timezone
from typing import Any, Callable

from write_queue import BATCH_SIZE, WriteBatch, WriteQueue

# LIKYLY_REC_LOG_QUEUE=off writes every trace at once even with Redis (the tests that read a
# trace right after the call).
ENABLED = os.environ.get("LIKYLY_REC_LOG_QUEUE", "on").lower() not in {"off", "0", "false"}
_queue = WriteQueue("rec", "recommendation traces", date="created_at", flush_seconds=1.0)


def enqueue(fields: dict[str, Any], write_now: Callable[..., None]) -> None:
    """Queue this trace, or write it at once (write_now(**fields)) without Redis."""
    if not (ENABLED and _queue.push([{**fields, "created_at": datetime.now(timezone.utc)}])):
        write_now(**fields)


def flush(write_batch: WriteBatch, *, limit: int = BATCH_SIZE) -> int:
    return _queue.flush(write_batch, limit=limit)


def pending() -> int:
    return _queue.pending()


def start(write_batch: WriteBatch) -> threading.Thread:
    return _queue.start(write_batch)
