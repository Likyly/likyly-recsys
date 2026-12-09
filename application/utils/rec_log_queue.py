"""The trace of every recommendation served (db.RecommendationModel) goes to PostgreSQL in
batches, through a list in Redis (shared_store.py), instead of one INSERT per call.

A busy store sends a recommendation call per page view: one INSERT each, about 15 ms away on
Supabase, held a worker of the API per call. Now a call only pushes its trace to Redis (well
under a millisecond) and a thread of each API process writes what is waiting every
FLUSH_SECONDS, up to BATCH_SIZE rows per statement. Several processes share the list safely:
each pop takes its rows away from the others.

The trace keeps the time of the call (created_at), not of the write. Nothing reads a trace in
the second that follows: events carry the recommendation_id themselves, and the traces only
feed analytics and the integration checks.

Without Redis (no REDIS_URL, Redis down) a trace is written at once, as before. If PostgreSQL
refuses a batch, it goes back to the list and is tried again; the list has no TTL, so Redis
never evicts it (maxmemory-policy volatile-lru).
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

import shared_store

QUEUE = shared_store.PREFIX + "q:rec"
FLUSH_SECONDS = 1.0
BATCH_SIZE = 500
# LIKYLY_REC_LOG_QUEUE=off writes every trace at once even with Redis (the tests that read a
# trace right after the call).
ENABLED = os.environ.get("LIKYLY_REC_LOG_QUEUE", "on").lower() not in {"off", "0", "false"}

logger = logging.getLogger(__name__)
_thread: Optional[threading.Thread] = None


def enqueue(fields: dict[str, Any], write_now: Callable[..., None]) -> None:
    """Queue this trace, or write it at once (write_now(**fields)) without Redis."""
    if ENABLED:
        row = {**fields, "created_at": datetime.now(timezone.utc).isoformat()}
        if shared_store.run(lambda c: c.rpush(QUEUE, json.dumps(row)), None) is not None:
            return
    write_now(**fields)


def flush(write_batch: Callable[[list[dict[str, Any]]], None], *, limit: int = BATCH_SIZE) -> int:
    """Writes up to `limit` waiting traces. How many were written."""
    raw = shared_store.run(lambda c: c.lpop(QUEUE, limit), None)
    if not raw:
        return 0
    rows = []
    for item in raw:
        row = json.loads(item)
        row["created_at"] = datetime.fromisoformat(row["created_at"])
        rows.append(row)
    try:
        write_batch(rows)
        return len(rows)
    except Exception as batch_error:
        error = batch_error
    # One by one: a row PostgreSQL will never take (its account deleted meanwhile) must not hold
    # the others back forever.
    written, refused = 0, []
    for item, row in zip(raw, rows):
        try:
            write_batch([row])
            written += 1
        except Exception:
            refused.append(item)
    if written == 0:
        # PostgreSQL is not taking anything: all back at the head of the list, in their order.
        shared_store.run(lambda c: c.lpush(QUEUE, *reversed(raw)), None)
        raise error
    if refused:
        logger.error("Dropped %s recommendation trace(s) PostgreSQL refused: %s", len(refused), error)
    return written


def pending() -> int:
    return shared_store.run(lambda c: c.llen(QUEUE), 0)


def start(write_batch: Callable[[list[dict[str, Any]]], None]) -> Optional[threading.Thread]:
    """The writing thread of this process (app.py's __main__, never at import: the tests)."""
    global _thread
    if not ENABLED or _thread is not None:
        return _thread

    def loop() -> None:
        while True:
            try:
                while flush(write_batch) >= BATCH_SIZE:
                    pass  # more waiting: no pause until the list is drained
            except Exception as error:
                logger.error("Recommendation traces not written, kept for the next round: %s", error)
                time.sleep(5 * FLUSH_SECONDS)
            time.sleep(FLUSH_SECONDS)

    _thread = threading.Thread(target=loop, name="rec-log-queue", daemon=True)
    _thread.start()
    return _thread
