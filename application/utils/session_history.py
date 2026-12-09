"""An anonymous visitor's recently viewed products, kept in Redis (shared_store.py).

Recommendations that follow the visit (Pro, and every block with no current product) read the
products the session viewed, on every call. In PostgreSQL that is a query per call; here, the
first call of a session reads PostgreSQL once and keeps the list TTL_SECONDS, and each product
view that follows is added at once (ingestion.record_events -> add_views).

PostgreSQL keeps every event all the same: attribution (clicks, orders, revenue per block),
popularity and training read them there. This list is only a faster copy of the latest ones,
and emptying the cache (rec_cache.purge) empties it too.

The TTL is not renewed by new views: a list seeded while a view was being written (the view
event and the recommendation call of a product page arrive together) can miss that view, and
is read again from PostgreSQL TTL_SECONDS later at most.
"""
from __future__ import annotations

from typing import Any, Callable, Iterable

import shared_store

TTL_SECONDS = 30 * 60
MAX_ITEMS = 30
# Always last in the list: a session with no view yet still has a list (Redis keeps no empty
# one), and removing a product viewed again (add_views) can never empty it.
_EMPTY = b"-"


def _key(client_id: int, product_type: str, session_id: str) -> str:
    return f"{shared_store.PREFIX}sess:{client_id}:{product_type}:{session_id}"


def recent(client_id: int, product_type: str, session_id: str, limit: int, load: Callable[[int], list[int]]) -> list[int]:
    """The session's last `limit` distinct viewed products, oldest first (as
    db.get_recent_viewed_work_ids_for_session). `load(n)` reads PostgreSQL."""
    if limit > MAX_ITEMS:
        return load(limit)
    name = _key(client_id, product_type, session_id)
    cached = shared_store.run(lambda c: c.lrange(name, 0, limit - 1), None)
    if cached:
        recent_first = [int(v) for v in cached if v != _EMPTY]
        return list(reversed(recent_first))
    rows = load(MAX_ITEMS)  # oldest first

    def seed(c: Any) -> None:
        pipe = c.pipeline(transaction=True)
        pipe.delete(name)
        pipe.rpush(name, *[str(w) for w in reversed(rows)], _EMPTY)
        pipe.expire(name, TTL_SECONDS)
        pipe.execute()
    if shared_store.enabled():
        shared_store.run(seed, None)
    return rows[-limit:] if limit else []


def add_views(client_id: int, product_type: str, views: Iterable[tuple[str, int]]) -> None:
    """(session_id, work_id) pairs just recorded, in the order they happened. Only lists already
    in Redis are updated: one missing is read from PostgreSQL, the new views included."""
    views = list(views)
    if not views or not shared_store.enabled():
        return

    def go(c: Any) -> None:
        pipe = c.pipeline(transaction=False)
        for session_id, work_id in views:
            name = _key(client_id, product_type, session_id)
            value = str(work_id)
            pipe.lrem(name, 0, value)
            pipe.lpushx(name, value)
            pipe.ltrim(name, 0, MAX_ITEMS)  # MAX_ITEMS products and the end marker
        pipe.execute()
    shared_store.run(go, None)
