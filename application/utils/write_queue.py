"""Rows waiting in Redis (shared_store.py) to be written to PostgreSQL in groups: the
recommendation traces (rec_log_queue.py) and the visitors' events (event_queue.py).

A call pushes its row to a list in Redis (well under a millisecond) instead of waiting for an
INSERT in a remote database. A thread of each API process writes what is waiting, up to
BATCH_SIZE rows per statement, one process at a time (a lock in Redis).

Nothing is lost on the way: rows leave the list only once PostgreSQL has them, so a process
stopped in the middle of a write (a deploy) leaves them to the next one. The list has no TTL,
so Redis never evicts it (maxmemory-policy volatile-lru), and Redis writes it to its disk
(appendonly). A row PostgreSQL will never take (its account deleted meanwhile) is dropped and
logged, without holding the others back; while PostgreSQL does not answer, all of them wait.
"""
from __future__ import annotations

import atexit
import json
import logging
import secrets
import threading
import time
from datetime import datetime
from typing import Any, Callable, Optional

from sqlalchemy.exc import DataError, IntegrityError

import shared_store

BATCH_SIZE = 500
# Longer than a write can take: past it, another process may write the same rows again.
LOCK_SECONDS = 60
DRAIN_SECONDS = 3.0
# What PostgreSQL (or its driver: a NUL character) refuses because of the row itself.
_REFUSED = (IntegrityError, DataError, ValueError)
_ID = "_q"

WriteBatch = Callable[[list[dict[str, Any]]], Any]
logger = logging.getLogger(__name__)


class WriteQueue:
    def __init__(self, name: str, what: str, *, date: str, flush_seconds: float):
        self.key = shared_store.PREFIX + "q:" + name
        self.what = what
        self.date = date  # the row's one datetime field
        self.flush_seconds = flush_seconds
        self._lock_key = self.key + ":lock"
        self._turn = threading.Lock()
        self._written: set[str] = set()  # in PostgreSQL but still in the list (Redis failed since)
        self._thread: Optional[threading.Thread] = None

    def push(self, rows: list[dict[str, Any]]) -> bool:
        """False when the rows are not in the queue (no Redis): the caller writes them itself."""
        if not shared_store.enabled():
            return False
        try:
            items = [json.dumps({**row, self.date: row[self.date].isoformat(), _ID: secrets.token_hex(8)}) for row in rows]
        except (TypeError, ValueError):
            return False
        return shared_store.run(lambda c: c.rpush(self.key, *items), None) is not None

    def pending(self) -> int:
        return shared_store.run(lambda c: c.llen(self.key), 0)

    def flush(self, write_batch: WriteBatch, *, limit: int = BATCH_SIZE) -> int:
        """Writes up to `limit` waiting rows. How many were written; 0 also when another process
        is writing."""
        with self._turn:
            if not self.pending():
                return 0
            token = secrets.token_hex(8)
            if not shared_store.run(lambda c: c.set(self._lock_key, token, nx=True, ex=LOCK_SECONDS), None):
                return 0
            try:
                raw = shared_store.run(lambda c: c.lrange(self.key, 0, limit - 1), None)
                if not raw:
                    return 0
                written = self._write(raw, write_batch)
                if shared_store.run(lambda c: c.ltrim(self.key, len(raw), -1), None):
                    self._written.clear()
                return written
            finally:
                shared_store.run(lambda c: c.delete(self._lock_key) if c.get(self._lock_key) == token.encode() else None, None)

    def _write(self, raw: list[bytes], write_batch: WriteBatch) -> int:
        ids, rows = [], []
        for item in raw:
            row = json.loads(item)
            queue_id = row.pop(_ID, None)
            if queue_id in self._written:
                continue
            row[self.date] = datetime.fromisoformat(row[self.date])
            ids.append(queue_id)
            rows.append(row)
        if not rows:
            return 0
        try:
            write_batch(rows)
            self._written.update(i for i in ids if i)
            return len(rows)
        except _REFUSED:
            pass
        # One by one: a row PostgreSQL will never take must not hold the others back.
        written = 0
        for queue_id, row in zip(ids, rows):
            try:
                write_batch([row])
                written += 1
            except _REFUSED as error:
                logger.error("Dropped a row PostgreSQL refused (%s): %s", self.what, error)
            if queue_id:
                self._written.add(queue_id)
        return written

    def drain(self, write_batch: WriteBatch) -> None:
        """What was waiting is written when this returns (DRAIN_SECONDS at most), for a caller
        about to read or change those rows. Costs one Redis read when nothing waits."""
        until = time.monotonic() + DRAIN_SECONDS
        try:
            while self.pending() and time.monotonic() < until:
                if not self.flush(write_batch):
                    time.sleep(0.02)
        except Exception as error:
            logger.error("Not written yet, kept in Redis (%s): %s", self.what, error)

    def start(self, write_batch: WriteBatch) -> threading.Thread:
        """The writing thread of this process (app.py's __main__, never at import: the tests)."""
        if self._thread is not None:
            return self._thread

        def loop() -> None:
            while True:
                try:
                    while self.flush(write_batch) >= BATCH_SIZE:
                        pass  # more waiting: no pause until the list is empty
                except Exception as error:
                    logger.error("Not written, kept for the next round (%s): %s", self.what, error)
                    time.sleep(5 * self.flush_seconds)
                time.sleep(self.flush_seconds)

        self._thread = threading.Thread(target=loop, name=f"write-queue-{self.what}", daemon=True)
        self._thread.start()
        atexit.register(self.drain, write_batch)
        return self._thread
