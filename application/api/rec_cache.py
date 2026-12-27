"""Cache of placement recommendations - in Redis when there is one (shared_store.py), else in
this process.

For a visitor with no user_id, a placement's answer for one product depends only on the catalog
and the placement's configuration (the "content" strategy: the products closest to the current
one). Every anonymous visitor of that product page would make LIKYLY compute the same list:
this cache keeps it until the catalog or the placement changes, CONTENT_TTL_SECONDS at most. An
hour was not enough: a shop's visits (and the crawlers') spread over hundreds of products, each
seen a few times a day, and nearly every call was computed again. Popular lists, which move with
the visits, are kept TTL_SECONDS.

A signed-in visitor's answer (and, on Pro, an anonymous visitor's when it follows the session)
is theirs alone: with Redis it is kept PERSONAL_TTL_SECONDS under a key of its own, and the
visitor's own events bump their generation (bump_visitor), so the answer follows what they do
- a purchase, an add to cart, a new product viewed - at once. What it saves is the same visitor
asking again with nothing new: a reload, a back button, a launch where everyone refreshes.
Without Redis these answers are not kept (as before Redis).

It empties itself, without anyone purging it:
- when the placement changes: its `version`/`updated_at` is part of the key;
- when the catalog changes: every item write (ingestion.py - the public API, imports and data
  source syncs all go through it) bumps that catalog's generation, part of the key too.
`purge()` empties it by hand (console button, MCP tool, API), with the visitors' recently
viewed lists kept in Redis (session_history.py).

`stamp()` tells caches kept outside LIKYLY (the WordPress plugin's transients) that a purge
happened: it changes with every purge of the account, and whenever the cache itself starts
empty (a restart of the API without Redis, of Redis with it).

What is cached is the list of presented items, never the response: each call still mints its
own recommendation_id and is logged, so attribution and analytics are unchanged.

`put_stale`/`get_stale` keep each block's last anonymous answer a day, out of reach of the
generations: what placement_service serves when computing fails or the API is overloaded.
"""
from __future__ import annotations

import hashlib
import pickle
import secrets
import threading
import time
from collections import OrderedDict
from typing import Any, Hashable, Optional

import hot_cache
import shared_store

TTL_SECONDS = 3600
CONTENT_TTL_SECONDS = 24 * 3600
PERSONAL_TTL_SECONDS = 60
STALE_TTL_SECONDS = 24 * 3600
MAX_ENTRIES = 50_000
# Strategies whose answer does not depend on who the anonymous visitor is.
CACHEABLE_STRATEGIES = {"content", "popular"}
# Context keys that say who the visitor is, rather than where they are.
IDENTITY_KEYS = {"user_id", "session_id", "anonymous_id"}

_lock = threading.Lock()
_entries: "OrderedDict[Hashable, tuple[float, Any]]" = OrderedDict()
_catalog_generation: dict[tuple[int, str], int] = {}
_client_generation: dict[int, int] = {}
_purges: dict[int, int] = {}
# Changes at every start: the cache starts empty, so caches built on stamp() must refresh too.
_BOOT = secrets.token_hex(4)
_stats = {"hits": 0, "misses": 0}


def is_cacheable_request(context: dict[str, Any], *, follows_session: bool = False) -> bool:
    """May this call share its answer with other visitors? Anonymous calls only: a user_id may
    switch the strategy to hybrid/collaborative. On a plan whose answers follow the visitor's
    session (Pro), a call that names a session is that visitor's own and is not shared either."""
    if context.get("user_id"):
        return False
    return not (follows_session and (context.get("session_id") or context.get("anonymous_id")))


def visitor(context: dict[str, Any]) -> Optional[str]:
    """Who a personal answer belongs to: the user id, else the session."""
    if context.get("user_id"):
        return f"u:{context['user_id']}"
    session = context.get("session_id") or context.get("anonymous_id")
    return f"s:{session}" if session else None


def _r(suffix: str) -> str:
    return shared_store.PREFIX + suffix


def _generations(client_id: int, product_type: str, who: Optional[str]) -> tuple[int, int, tuple[int, int]]:
    """(account, catalog, (visitor, model)) generations - Redis's when it answers, so every process of
    the API sees the same purges; this process's otherwise."""
    names = [_r(f"gen:c:{client_id}"), _r(f"gen:k:{client_id}:{product_type}")]
    if who:  # a personal answer also follows the visitor's events and the model it came from
        names += [_r(f"gen:v:{client_id}:{who}"), _r(f"gen:m:{client_id}:{product_type}")]
    values = shared_store.run(lambda c: c.mget(names), None)
    if values is not None:
        nums = [int(v) if v is not None else 0 for v in values] + [0, 0]
        return nums[0], nums[1], (nums[2], nums[3])
    return _client_generation.get(client_id, 0), _catalog_generation.get((client_id, product_type), 0), (0, 0)


def key(client_id: int, placement: dict[str, Any], context: dict[str, Any], limit: int, *, personal: bool = False) -> tuple:
    """The cache key of this call. personal=False: the answer shared by every anonymous visitor
    (who the visitor is left out). personal=True: this visitor's own answer."""
    product_type = placement.get("product_type") or ""
    who = visitor(context) if personal else None
    account_gen, catalog_gen, visitor_gen = _generations(client_id, product_type, who)
    # Context keys that change the answer (filters, category pages...), minus who the visitor is
    # unless the answer is theirs.
    shape = tuple(sorted((k, repr(v)) for k, v in context.items() if personal or k not in IDENTITY_KEYS))
    return (
        client_id,
        placement["slug"],
        placement.get("version"),
        str(placement.get("updated_at")),
        account_gen,
        catalog_gen,
        limit,
        shape,
        ("visitor", who, visitor_gen) if personal else None,
    )


def _digest(parts: Any) -> str:
    return hashlib.sha1(repr(parts).encode()).hexdigest()


def _redis_key(cache_key: tuple) -> str:
    return _r(f"rec:{cache_key[0]}:{cache_key[1]}:{_digest(cache_key)}")


def _stale_key(cache_key: tuple) -> str:
    # Without the generations (cache_key[4], [5]): a stale answer outlives a catalog write.
    return _r(f"stale:{cache_key[0]}:{cache_key[1]}:{_digest((cache_key[:4], cache_key[6:]))}")


def get(cache_key: tuple, *, now: Optional[float] = None) -> Any:
    if now is None and shared_store.enabled():
        raw = shared_store.run(lambda c: c.get(_redis_key(cache_key)), None)
        if raw is not None:
            with _lock:
                _stats["hits"] += 1
            return pickle.loads(raw)
        if shared_store.enabled():  # a real miss, not Redis failing: no need to look here
            with _lock:
                _stats["misses"] += 1
            return None
    now = time.monotonic() if now is None else now
    with _lock:
        hit = _entries.get(cache_key)
        if hit is None or hit[0] <= now:
            if hit is not None:
                del _entries[cache_key]
            _stats["misses"] += 1
            return None
        _entries.move_to_end(cache_key)
        _stats["hits"] += 1
        return hit[1]


def put(cache_key: tuple, value: Any, *, ttl: float = TTL_SECONDS, now: Optional[float] = None, local: bool = True) -> None:
    """local=False: Redis only (a personal answer, not kept in this process without Redis)."""
    if now is None:
        stored = shared_store.run(lambda c: c.set(_redis_key(cache_key), pickle.dumps(value, protocol=5), ex=int(ttl)), None)
        if stored or not local:
            return
    now = time.monotonic() if now is None else now
    with _lock:
        _entries[cache_key] = (now + ttl, value)
        _entries.move_to_end(cache_key)
        while len(_entries) > MAX_ENTRIES:
            _entries.popitem(last=False)


def shared_ttl(strategy: str) -> int:
    """How long an answer shared by anonymous visitors is kept."""
    return CONTENT_TTL_SECONDS if strategy == "content" else TTL_SECONDS


def put_stale(cache_key: tuple, value: Any) -> None:
    shared_store.run(lambda c: c.set(_stale_key(cache_key), pickle.dumps(value, protocol=5), ex=STALE_TTL_SECONDS), None)


def get_stale(cache_key: tuple) -> Any:
    raw = shared_store.run(lambda c: c.get(_stale_key(cache_key)), None)
    return pickle.loads(raw) if raw is not None else None


def bump_catalog(client_id: int, product_type: str) -> None:
    """An item of this catalog was written or deleted: its cached answers are stale."""
    with _lock:
        k = (client_id, product_type)
        _catalog_generation[k] = _catalog_generation.get(k, 0) + 1
    shared_store.run(lambda c: c.incr(_r(f"gen:k:{client_id}:{product_type}")), None)


def bump_visitors(client_id: int, visitors: set[str]) -> None:
    """These visitors did something (an event): their personal answers are stale. `visitors`
    as visitor() spells them ("u:<user_id>", "s:<session>")."""
    if not visitors:
        return

    def go(c: Any) -> None:
        pipe = c.pipeline(transaction=False)
        for who in visitors:
            name = _r(f"gen:v:{client_id}:{who}")
            pipe.incr(name)
            pipe.expire(name, PERSONAL_TTL_SECONDS * 2)  # outlives the answers it guards
        pipe.execute()
    shared_store.run(go, None)


def purge(client_id: int, slug: Optional[str] = None) -> int:
    """Drop this account's cached answers (one placement's, or all). Returns how many."""
    with _lock:
        doomed = [k for k in _entries if k[0] == client_id and (slug is None or k[1] == slug)]
        for k in doomed:
            del _entries[k]
        if slug is None:
            _client_generation[client_id] = _client_generation.get(client_id, 0) + 1
        _purges[client_id] = _purges.get(client_id, 0) + 1
    target = f"{client_id}:{slug}:*" if slug else f"{client_id}:*"
    purged = len(doomed) + shared_store.delete_matching(f"rec:{target}")
    shared_store.delete_matching(f"stale:{target}")
    if slug is None:
        shared_store.run(lambda c: c.incr(_r(f"gen:c:{client_id}")), None)
        shared_store.delete_matching(f"sess:{client_id}:*")  # the visitors' recently viewed lists
    shared_store.run(lambda c: c.incr(_r(f"purges:{client_id}")), None)
    hot_cache.drop_client(client_id)  # "fresh recommendations now" also means fresh popularity
    return purged


def stamp(client_id: int) -> str:
    """Changes with every purge of this account (one placement's or all) and whenever the cache
    starts empty."""
    def from_redis(c: Any) -> str:
        boot_key = _r("boot")
        c.set(boot_key, secrets.token_hex(4), nx=True)  # gone when Redis restarts empty
        boot, purges = c.mget([boot_key, _r(f"purges:{client_id}")])
        return f"r{boot.decode()}.{int(purges or 0)}"
    shared = shared_store.run(from_redis, None)
    if shared is not None:
        return shared
    with _lock:
        return f"{_BOOT}.{_purges.get(client_id, 0)}"


def count(client_id: int, slug: Optional[str] = None, *, now: Optional[float] = None) -> int:
    now = time.monotonic() if now is None else now
    with _lock:
        local = sum(1 for k, (exp, _) in _entries.items() if k[0] == client_id and (slug is None or k[1] == slug) and exp > now)
    return local + shared_store.count_matching(f"rec:{client_id}:{slug}:*" if slug else f"rec:{client_id}:*")


def stats() -> dict[str, int]:
    with _lock:
        return dict(_stats)


def clear() -> None:
    """Tests only."""
    with _lock:
        _entries.clear()
        _catalog_generation.clear()
        _client_generation.clear()
        _purges.clear()
        _stats.update(hits=0, misses=0)
    shared_store.delete_matching("*")
    hot_cache.clear()
