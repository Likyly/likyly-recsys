"""Redis, shared by every process of the API (REDIS_URL, e.g. redis://recsys-redis:6379/0).

What lives there (prefix `likyly:`):
- catver:* each catalog's version (db.catalog_version): renewed by every write to it;
- rec:*    recommendation answers (rec_cache.py): a day at most when anonymous, a minute when they
           are one visitor's own (signed in, or a Pro session);
- stale:*  the last anonymous answer of each block, a day: what a block gets when computing
           it fails or the API is overloaded (placement_service.run_recommend);
- gen:*    generations - a purge, a catalog write or a visitor's new event bumps one, and the
           answers keyed with the old value are no longer read;
- sess:*   a visitor's recently viewed products (session_history.py), an hour at most;
- cat:*    a copy of each catalog (catalog_copy.py), a week: a process that starts reads the
           differences from PostgreSQL, not every catalog;
- evt:*    the event_ids of the last hour's views and clicks (event_queue.py);
- job:*, turn:*, note:*  the trainings: their status, the catalogs being trained, what was put off
           (shared_jobs.py);
- audit:*  the site audits being followed, and the pages sent for one (audit_jobs.py);
- q:rec, q:evt  the recommendation traces and the events waiting to be written to PostgreSQL
           (write_queue.py).

Redis is a help, never a requirement: without REDIS_URL, or while Redis does not answer, every
caller falls back to what it did before Redis (in-process caches, direct writes). A failed call
pauses Redis for PAUSE_SECONDS so a dead Redis costs one short timeout, not one per request.
Every key carries a TTL but the queues: with `maxmemory-policy volatile-lru` Redis evicts
old answers when full, never a row waiting to be written.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Callable, Optional, TypeVar

try:
    import redis
except ImportError:  # the package is in requirements.txt; tolerated so a bare checkout still runs
    redis = None  # type: ignore[assignment]

PREFIX = "likyly:"
PAUSE_SECONDS = 10.0
# Redis runs next to the API: an answer takes well under a millisecond. Beyond this, the API
# would rather compute or read PostgreSQL than wait.
SOCKET_TIMEOUT = 0.25

logger = logging.getLogger(__name__)
T = TypeVar("T")

_lock = threading.Lock()
_client: Any = None
_client_url: Optional[str] = None
_injected: Any = None
_paused_until = 0.0


def use(client: Any) -> None:
    """Tests: use this client (a fakeredis instance), or None to go back to REDIS_URL."""
    global _injected, _paused_until
    _injected = client
    _paused_until = 0.0


def client() -> Any:
    """The Redis client, or None: no REDIS_URL, or Redis paused after a failure."""
    global _client, _client_url
    if _injected is not None:
        return _injected if time.monotonic() >= _paused_until else None
    url = os.environ.get("REDIS_URL", "").strip()
    if not url or redis is None or time.monotonic() < _paused_until:
        return None
    with _lock:
        if _client is None or _client_url != url:
            _client = redis.Redis.from_url(
                url, socket_timeout=SOCKET_TIMEOUT, socket_connect_timeout=SOCKET_TIMEOUT,
                health_check_interval=30,
            )
            _client_url = url
        return _client


def enabled() -> bool:
    return client() is not None


def configured() -> bool:
    """There is a Redis, answering or not: other processes of the API may be at work."""
    return _injected is not None or bool(redis is not None and os.environ.get("REDIS_URL", "").strip())


def failed(error: Exception) -> None:
    """A Redis call failed: pause Redis for PAUSE_SECONDS (callers fall back meanwhile)."""
    global _paused_until
    first = time.monotonic() >= _paused_until
    _paused_until = time.monotonic() + PAUSE_SECONDS
    if first:
        logger.warning("Redis unavailable, paused %ss: %s", PAUSE_SECONDS, error)


def run(fn: Callable[[Any], T], default: T) -> T:
    """fn(redis_client), or `default` without Redis or when the call fails."""
    c = client()
    if c is None:
        return default
    try:
        return fn(c)
    except Exception as error:  # redis.RedisError, a timeout, a dropped connection
        failed(error)
        return default


def delete_matching(pattern: str) -> int:
    """Deletes the keys matching PREFIX + pattern (SCAN, never KEYS). How many, 0 without Redis."""
    def go(c: Any) -> int:
        doomed = 0
        batch: list[Any] = []
        for k in c.scan_iter(match=PREFIX + pattern, count=500):
            batch.append(k)
            if len(batch) >= 500:
                doomed += c.delete(*batch)
                batch = []
        if batch:
            doomed += c.delete(*batch)
        return doomed
    return run(go, 0)


def count_matching(pattern: str) -> int:
    return run(lambda c: sum(1 for _ in c.scan_iter(match=PREFIX + pattern, count=500)), 0)
