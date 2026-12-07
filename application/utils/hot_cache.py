"""Short-lived in-process cache for the reads every recommendation call makes and that rarely
change: a catalog's products, its popularity scores, an account's event types and its plan.

The database is not on the API's machine (Supabase, about 14 ms a round trip): reading these
again on every call made a recommendation cost over a second on its own. rec_cache.py keeps
whole answers, but only for calls it may share between visitors; this one also speeds up the
calls it can't share (a signed-in visitor, or a Pro plan's answers that follow the session).

Each entry lives TTL_SECONDS at most, and the writes that change it drop it at once (db.py:
products, plans, event types). A write made by another process (a script run with docker exec)
is seen when the entry expires. Popularity is only kept for its TTL: new events show within a
minute. In-process on purpose, like rec_cache.py: the API runs as a single process.

Callers get a copy of what is kept, so changing what they got never changes the cache.
"""
from __future__ import annotations

import copy
import threading
import time
from typing import Any, Callable, Hashable

TTL_SECONDS = 60.0

_lock = threading.Lock()
_entries: dict[tuple, tuple[float, Any]] = {}


def _copy(value: Any) -> Any:
    take = getattr(value, "copy", None)
    if callable(take) and hasattr(value, "columns"):  # a DataFrame: its own copy is enough
        return take()
    return copy.deepcopy(value)


def get_or_load(key: tuple[Hashable, ...], load: Callable[[], Any], *, ttl: float = TTL_SECONDS) -> Any:
    now = time.monotonic()
    with _lock:
        hit = _entries.get(key)
    if hit is not None and hit[0] > now:
        return _copy(hit[1])
    value = load()
    with _lock:
        _entries[key] = (now + ttl, value)
    return _copy(value)


def drop(*prefix: Hashable) -> None:
    """Forget every entry whose key starts with `prefix`: ("products", 12) drops every catalog
    of account 12, ("products", 12, "shoes") that catalog only."""
    n = len(prefix)
    with _lock:
        for k in [k for k in _entries if k[:n] == prefix]:
            del _entries[k]


def drop_client(client_id: int) -> None:
    with _lock:
        for k in [k for k in _entries if len(k) > 1 and k[1] == client_id]:
            del _entries[k]


def clear() -> None:
    with _lock:
        _entries.clear()
