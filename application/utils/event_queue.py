"""The events a page sends on its own - views, impressions, clicks - go to PostgreSQL in groups,
through Redis (write_queue.py). They are nearly all the events, and a visitor's browser waited
half a second for each one's INSERT.

Everything else is still written before the answer: a purchase or an add to cart (rare, and the
shop's revenue), an event type of the workspace's own, a big batch (already one statement).

What needs the events of the last seconds asks for them to be written first
(db.write_waiting_events): attributing a purchase to the click before it, linking a session to a
user, erasing a user or a catalog, the integration checks. A visitor's recently viewed products
do not wait: they are also kept in Redis (session_history.py).

`event_id` keeps its meaning: PostgreSQL ignores one it already has. The answer's `duplicate` is
known from Redis, for an event sent again within REPLAY_SECONDS.
"""
from __future__ import annotations

import os
from typing import Any

import shared_store
from write_queue import WriteQueue

TYPES = frozenset({"view", "impression", "click"})
MAX_ROWS = 100
REPLAY_SECONDS = 3600
# LIKYLY_EVENT_QUEUE=off writes every event at once even with Redis.
ENABLED = os.environ.get("LIKYLY_EVENT_QUEUE", "on").lower() not in {"off", "0", "false"}
queue = WriteQueue("evt", "events", date="occurred_at", flush_seconds=2.0)


def push(rows: list[dict[str, Any]]) -> bool:
    """False when the caller must write them now. Every row needs its occurred_at."""
    if not ENABLED or len(rows) > MAX_ROWS or any(row["event_type"] not in TYPES for row in rows):
        return False
    return queue.push(rows)


def count_replays(rows: list[dict[str, Any]]) -> int:
    """How many carry an event_id already sent in the last REPLAY_SECONDS (or twice in `rows`)."""
    names = [f"{shared_store.PREFIX}evt:{row['client_id']}:{row['event_id']}" for row in rows if row.get("event_id")]
    if not names:
        return 0

    def go(c: Any) -> int:
        pipe = c.pipeline(transaction=False)
        for name in names:
            pipe.set(name, 1, nx=True, ex=REPLAY_SECONDS)
        return sum(1 for new in pipe.execute() if not new)
    return shared_store.run(go, 0)
