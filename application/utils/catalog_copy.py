"""A copy of each catalog, kept up to date by reading only what changed.

The database is remote and its outgoing traffic is metered (hot_cache.py). A whole catalog is
0.35 MB for 500 products: reading it again each time one price changed was most of what LIKYLY
still took out of the database. `refresh` brings a copy up to date in three steps, each one only
when the one before is not enough, all in one snapshot of the database:

1. the catalog's state, as one line: how many products, and the sum of their write times
   (updated_at, in microseconds). The same as the copy's: nothing more is read;
2. the products written since the copy's newest one: a price change costs that product, 1 KB;
3. the write time of every product, when the state still differs (a product was deleted, or two
   writes crossed): removed products leave the copy, the others that differ are read.

So a copy that is returned always has the database's exact state, however old it was.

Copies live in this process, and in Redis (shared_store.py) for the next one: a deploy reads the
differences, not every catalog. A product changed directly in SQL without its updated_at is seen
at the next complete read, FULL_READ_SECONDS at most.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import zlib
from collections import OrderedDict
from typing import Any, Callable, ContextManager, Optional

from sqlalchemy import text

import shared_store

FULL_READ_SECONDS = 24 * 3600
REDIS_TTL_SECONDS = 7 * 24 * 3600
# A catalog being imported changes at every call: its copy in Redis may be a little behind, the
# next process reads the difference.
REDIS_SAVE_EVERY_SECONDS = 60
MAX_REDIS_BYTES = 8 * 1024 * 1024
MAX_ROWS = 60_000  # in this process, all catalogs together

FIELDS = ("title", "description", "genre_1", "author", "year", "url", "price")
# A row: (updated_at in microseconds, external id, *FIELDS, properties)
STAMP, EXTERNAL_ID, PROPERTIES = 0, 1, len(FIELDS) + 2

_STAMP_SQL = "(EXTRACT(EPOCH FROM p.updated_at) * 1000000)::bigint"
_SCOPE_SQL = "p.client_id = :client_id AND p.product_type = :product_type"
_STATE = text(f"SELECT count(*), COALESCE(sum({_STAMP_SQL}), 0)::text FROM products p WHERE {_SCOPE_SQL}")
_STAMPS = text(f"SELECT p.work_id, {_STAMP_SQL} FROM products p WHERE {_SCOPE_SQL}")
_ROWS = (
    f"SELECT p.work_id, {_STAMP_SQL}, m.external_id, {', '.join(f'p.{f}' for f in FIELDS)}, p.properties "
    "FROM products p LEFT JOIN id_map m ON m.client_id = p.client_id AND m.product_type = p.product_type "
    f"AND m.kind = 'item' AND m.internal_id = p.work_id WHERE {_SCOPE_SQL}"
)
_ALL_ROWS = text(_ROWS)
_NEWER_ROWS = text(_ROWS + " AND p.updated_at > TIMESTAMPTZ 'epoch' + :since * INTERVAL '1 microsecond'")
_SOME_ROWS = text(_ROWS + " AND p.work_id = ANY(:work_ids)")

logger = logging.getLogger(__name__)
_guard = threading.Lock()
_copies: "OrderedDict[tuple[int, str], CatalogCopy]" = OrderedDict()
_refreshing: dict[tuple[int, str], threading.Lock] = {}
_saved_at: dict[tuple[int, str], float] = {}


class CatalogCopy:
    """A catalog at one moment. Never changed once built, and shared: only read it."""

    def __init__(self, rows: dict[int, tuple], read_at: float):
        self.rows = rows
        self.read_at = read_at  # when it was last read completely (time.time())
        self.state = (len(rows), sum(r[STAMP] for r in rows.values()))
        self.newest = max((r[STAMP] for r in rows.values()), default=0)


def _by_work_id(result: Any) -> dict[int, tuple]:
    return {row[0]: tuple(row[1:]) for row in result}


def bring_up_to_date(conn: Any, client_id: int, product_type: str, have: Optional[CatalogCopy]) -> CatalogCopy:
    """`have` itself when nothing changed. `conn` must see one snapshot (REPEATABLE READ)."""
    scope = {"client_id": client_id, "product_type": product_type}
    if have is None or not have.rows or time.time() - have.read_at > FULL_READ_SECONDS:
        return CatalogCopy(_by_work_id(conn.execute(_ALL_ROWS, scope)), time.time())
    count, stamps = conn.execute(_STATE, scope).one()
    state = (count, int(stamps))
    if state == have.state:
        return have
    if not count:
        return CatalogCopy({}, time.time())
    rows = {**have.rows, **_by_work_id(conn.execute(_NEWER_ROWS, {**scope, "since": have.newest}))}
    found = CatalogCopy(rows, have.read_at)
    if found.state == state:
        return found
    current = {work_id: stamp for work_id, stamp in conn.execute(_STAMPS, scope)}
    rows = {w: r for w, r in rows.items() if current.get(w) == r[STAMP]}
    missing = [w for w in current if w not in rows]
    if missing:
        rows.update(_by_work_id(conn.execute(_SOME_ROWS, {**scope, "work_ids": missing})))
    return CatalogCopy(rows, have.read_at)


def refresh(snapshot: Callable[[], ContextManager[Any]], client_id: int, product_type: str) -> CatalogCopy:
    """This catalog as the database has it now. `snapshot()` opens a connection that sees one
    snapshot. One caller at a time per catalog: the others then find it up to date."""
    key = (client_id, product_type)
    with _guard:
        turn = _refreshing.setdefault(key, threading.Lock())
    with turn:
        with _guard:
            have = _copies.get(key)
        known = have if have is not None else _from_redis(key)
        with snapshot() as conn:
            now = bring_up_to_date(conn, client_id, product_type, known)
        _keep(key, now)
        if now is not known:
            _to_redis(key, now)
        return now


def _keep(key: tuple[int, str], value: CatalogCopy) -> None:
    with _guard:
        _copies[key] = value
        _copies.move_to_end(key)
        total = sum(len(c.rows) for c in _copies.values())
        while total > MAX_ROWS and len(_copies) > 1:
            total -= len(_copies.popitem(last=False)[1].rows)


def _redis_key(client_id: int, product_type: str) -> str:
    return f"{shared_store.PREFIX}cat:1:{client_id}:{product_type}"  # 1: the shape of a row


def _from_redis(key: tuple[int, str]) -> Optional[CatalogCopy]:
    raw = shared_store.run(lambda c: c.get(_redis_key(*key)), None)
    if not raw:
        return None
    try:
        kept = json.loads(zlib.decompress(raw))
        return CatalogCopy({r[0]: tuple(r[1:]) for r in kept["rows"]}, kept["read_at"])
    except (ValueError, KeyError, IndexError, TypeError, zlib.error) as error:
        logger.warning("Catalog copy in Redis not readable, read from the database: %s", error)
        return None


def _to_redis(key: tuple[int, str], value: CatalogCopy) -> None:
    if not shared_store.enabled() or time.monotonic() - _saved_at.get(key, float("-inf")) < REDIS_SAVE_EVERY_SECONDS:
        return
    raw = zlib.compress(json.dumps({"read_at": value.read_at, "rows": [(w, *r) for w, r in value.rows.items()]}).encode(), 1)
    if len(raw) <= MAX_REDIS_BYTES:
        shared_store.run(lambda c: c.set(_redis_key(*key), raw, ex=REDIS_TTL_SECONDS), None)
        _saved_at[key] = time.monotonic()


def forget_client(client_id: int) -> None:
    with _guard:
        for key in [k for k in _copies if k[0] == client_id]:
            del _copies[key]
    shared_store.delete_matching(f"cat:1:{client_id}:*")


def clear() -> None:
    """Tests only: as a process that just started (Redis keeps its copies)."""
    with _guard:
        _copies.clear()
        _saved_at.clear()
