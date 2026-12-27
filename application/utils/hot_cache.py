"""In-process cache for the reads every recommendation call makes and that rarely change: a
catalog (its products, ids, properties, similarity), its popularity scores, an account's event
types and plan, its placements, its API keys.

The database is not on the API's machine (Supabase: about 14 ms a round trip, and its outgoing
traffic is metered). A page view must not read it when nothing changed: rec_cache.py keeps whole
answers, this cache keeps what computing an answer needs.

A catalog that changed is not read again as a whole: catalog_copy.py keeps a copy of it and
reads the differences.

How an entry stops being served:
- the write that changes it drops it at once (`drop`, called by db.py);
- a catalog's entries also carry the catalog's `version` (db.catalog_version, a token kept in
  Redis that every catalog write renews): a write made by another process is seen on the next
  read. That is what lets them live CATALOG_TTL_SECONDS instead of TTL_SECONDS;
- at the latest when its TTL ends: a row changed directly in SQL is seen then.

A value whose load overlapped a drop is returned but not kept: it may be the old one.

Callers get a copy of what is kept, so changing what they got never changes the cache - except
with copied=False, for big values the caller promises to only read.
"""
from __future__ import annotations

import copy
import threading
import time
from typing import Any, Callable, Hashable, Optional

TTL_SECONDS = 60.0
CATALOG_TTL_SECONDS = 3600.0
POPULARITY_TTL_SECONDS = 600.0
MAX_ENTRIES = 5000

_lock = threading.Lock()
_entries: dict[tuple, tuple[float, Any, Optional[str]]] = {}
_drops = 0


def _copy(value: Any) -> Any:
    take = getattr(value, "copy", None)
    if callable(take) and hasattr(value, "columns"):  # a DataFrame: its own copy is enough
        return take()
    return copy.deepcopy(value)


def _live(key: tuple, version: Optional[str]) -> Optional[tuple[float, Any, Optional[str]]]:
    with _lock:
        hit = _entries.get(key)
    return hit if hit is not None and hit[0] > time.monotonic() and hit[2] == version else None


def get_or_load(
    key: tuple[Hashable, ...], load: Callable[[], Any], *,
    ttl: float = TTL_SECONDS, version: Optional[str] = None, copied: bool = True,
) -> Any:
    """`version`: read by the caller BEFORE this call; an entry kept under another one is ignored."""
    hit = _live(key, version)
    if hit is not None:
        return _copy(hit[1]) if copied else hit[1]
    with _lock:
        before = _drops
    value = load()
    now = time.monotonic()
    with _lock:
        if _drops == before:
            _entries[key] = (now + ttl, value, version)
            if len(_entries) > MAX_ENTRIES:
                _shrink(now)
    return _copy(value) if copied else value


def peek(key: tuple[Hashable, ...], *, version: Optional[str] = None) -> Any:
    """What is kept (not a copy: only read it), or None. Never loads."""
    hit = _live(key, version)
    return hit[1] if hit is not None else None


def forget(key: tuple[Hashable, ...]) -> None:
    """Drop this one entry."""
    with _lock:
        _entries.pop(key, None)


def _shrink(now: float) -> None:
    """Expired entries out, then the ones closest to expiring (called with the lock held)."""
    for k in [k for k, entry in _entries.items() if entry[0] <= now]:
        del _entries[k]
    for k in sorted(_entries, key=lambda k: _entries[k][0])[: max(0, len(_entries) - MAX_ENTRIES)]:
        del _entries[k]


def drop(*prefix: Hashable) -> None:
    """Forget every entry whose key starts with `prefix`: ("products", 12) drops every catalog
    of account 12, ("products", 12, "shoes") that catalog only."""
    global _drops
    n = len(prefix)
    with _lock:
        _drops += 1
        for k in [k for k in _entries if k[:n] == prefix]:
            del _entries[k]


def drop_client(client_id: int) -> None:
    global _drops
    with _lock:
        _drops += 1
        for k in [k for k in _entries if len(k) > 1 and k[1] == client_id]:
            del _entries[k]


def clear() -> None:
    global _drops
    with _lock:
        _drops += 1
        _entries.clear()
