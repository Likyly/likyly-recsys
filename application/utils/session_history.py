"""A visitor's recently viewed products, kept in Redis (shared_store.py).

Recommendations that follow the visit (Pro, and every block with no current product) read the
products the visitor viewed, on every call. Two lists, both most recent first:

- the latest views, added as they arrive (ingestion.record_events -> add_views), for a session
  and for a signed-in user. They are here before PostgreSQL has them: events are written there in
  groups (event_queue.py), and the view event and the recommendation call of a product page
  arrive together;
- for a session, what PostgreSQL had when its first call read it (`recent`), kept TTL_SECONDS:
  one query per visit instead of one per call.

A reader gets the first list, then the second without repeats. PostgreSQL keeps every event all
the same: attribution (clicks, orders, revenue per block), popularity and training read them
there. Emptying the cache (rec_cache.purge) empties these lists too.
"""
from __future__ import annotations

from typing import Any, Callable, Iterable, Optional

import shared_store

TTL_SECONDS = 30 * 60
# Outlives the list read from PostgreSQL: a view it misses must still be here until it is read again.
LATEST_TTL_SECONDS = 2 * TTL_SECONDS
MAX_ITEMS = 30
# Always last in the list read from PostgreSQL: a session with no view yet still has a list
# (Redis keeps no empty one).
_EMPTY = b"-"


def session(session_id: str) -> str:
    return f"s:{session_id}"


def user(internal_user_id: int) -> str:
    return f"u:{internal_user_id}"


def _key(client_id: int, product_type: str, session_id: str) -> str:
    return f"{shared_store.PREFIX}sess:{client_id}:{product_type}:{session_id}"


def _latest_key(client_id: int, product_type: str, who: str) -> str:
    return f"{shared_store.PREFIX}sess:{client_id}:+:{product_type}:{who}"  # no catalog is named "+"


def _merged(latest: Iterable[Any], older_recent_first: Iterable[int], limit: int) -> list[int]:
    """The last `limit` distinct products, oldest first."""
    distinct = list(dict.fromkeys([*(int(v) for v in latest), *older_recent_first]))
    return list(reversed(distinct[:limit]))


def with_latest(client_id: int, product_type: str, who: str, limit: int, rows: list[int]) -> list[int]:
    """`rows` (read from PostgreSQL, oldest first) completed with this visitor's latest views."""
    latest = shared_store.run(lambda c: c.lrange(_latest_key(client_id, product_type, who), 0, MAX_ITEMS - 1), None)
    return _merged(latest, reversed(rows), limit) if latest else rows


def recent(client_id: int, product_type: str, session_id: str, limit: int, load: Callable[[int], list[int]]) -> list[int]:
    """The session's last `limit` distinct viewed products, oldest first (as
    db.get_recent_viewed_work_ids_for_session). `load(n)` reads PostgreSQL."""
    if limit > MAX_ITEMS:
        return with_latest(client_id, product_type, session(session_id), limit, load(limit))
    name = _key(client_id, product_type, session_id)
    nothing: list[list[bytes]] = [[], []]

    def both(c: Any) -> list[list[bytes]]:
        pipe = c.pipeline(transaction=False)
        pipe.lrange(_latest_key(client_id, product_type, session(session_id)), 0, MAX_ITEMS - 1)
        pipe.lrange(name, 0, MAX_ITEMS)
        return pipe.execute()
    latest, kept = shared_store.run(both, nothing)
    if kept:
        return _merged(latest, [int(v) for v in kept if v != _EMPTY], limit)
    rows = load(MAX_ITEMS)

    def seed(c: Any) -> None:
        pipe = c.pipeline(transaction=True)
        pipe.delete(name)
        pipe.rpush(name, *[str(w) for w in reversed(rows)], _EMPTY)
        pipe.expire(name, TTL_SECONDS)
        pipe.execute()
    if shared_store.enabled():
        shared_store.run(seed, None)
    return _merged(latest, reversed(rows), limit)


def add_views(client_id: int, product_type: str, views: Iterable[tuple[str, int]]) -> None:
    """(session(...) or user(...), work_id) pairs just recorded, in the order they happened."""
    views = list(views)
    if not views or not shared_store.enabled():
        return

    def go(c: Any) -> None:
        pipe = c.pipeline(transaction=False)
        for who, work_id in views:
            name = _latest_key(client_id, product_type, who)
            pipe.lrem(name, 0, str(work_id))
            pipe.lpush(name, str(work_id))
            pipe.ltrim(name, 0, MAX_ITEMS - 1)
            pipe.expire(name, LATEST_TTL_SECONDS)
        pipe.execute()
    shared_store.run(go, None)


def forget(client_id: int, product_type: Optional[str] = None, who: Optional[str] = None) -> None:
    """One visitor's latest views, or every list of the account."""
    if product_type is not None and who is not None:
        name = _latest_key(client_id, product_type, who)
        shared_store.run(lambda c: c.delete(name), None)
    else:
        shared_store.delete_matching(f"sess:{client_id}:*")
