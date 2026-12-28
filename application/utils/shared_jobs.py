"""What two processes of the API must know of each other's work (Redis, shared_store.py):

- Jobs: a background job's status, asked for by a page that may reach any process;
- Turns: work done once at a time across processes (a catalog's training);
- Notes: a small fact one process leaves for the others (why a retrain was skipped today).

Without Redis each of them is what it was before: a dict or a set of this process.

A job and a turn belong to the process doing the work, which says so again every BEAT_SECONDS. When
that process stops (a deploy, a crash), nobody does, and both are gone LEASE_SECONDS later: a job
never looks "running" for ever, a catalog never stays locked.
"""
from __future__ import annotations

import json
import logging
import secrets
import threading
import time
from datetime import datetime
from typing import Any, Callable, Hashable, Iterator, Optional

import shared_store

LEASE_SECONDS = 60
BEAT_SECONDS = 10.0
JOB_TTL_SECONDS = 7 * 86400  # a finished job's status
NOTE_TTL_SECONDS = 2 * 86400

logger = logging.getLogger(__name__)
_UNREACHABLE: Any = object()


def _dumps(value: dict) -> str:
    def other(v: Any) -> Any:
        return {"$date": v.isoformat()} if isinstance(v, datetime) else float(v)  # numpy's numbers
    return json.dumps(value, default=other)


def _loads(raw: bytes) -> dict:
    return json.loads(raw, object_hook=lambda d: datetime.fromisoformat(d["$date"]) if set(d) == {"$date"} else d)


def _name(kind: str, key: Hashable) -> str:
    parts = key if isinstance(key, tuple) else (key,)
    return shared_store.PREFIX + ":".join([kind, *map(str, parts)])


class _Heartbeat:
    """One thread repeating, every BEAT_SECONDS, what this process is still doing; it ends when
    there is nothing left to repeat."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._beats: dict[str, Callable[[], None]] = {}
        self._running = False

    def add(self, name: str, beat: Callable[[], None]) -> None:
        with self._lock:
            self._beats[name] = beat
            if not self._running:
                self._running = True
                threading.Thread(target=self._loop, name="shared-jobs-heartbeat", daemon=True).start()

    def remove(self, name: str) -> None:
        with self._lock:
            self._beats.pop(name, None)

    def _loop(self) -> None:
        while True:
            time.sleep(BEAT_SECONDS)
            with self._lock:
                if not self._beats:
                    self._running = False
                    return
                beats = list(self._beats.values())
            for beat in beats:
                try:
                    beat()
                except Exception:  # noqa: BLE001 - the other beats must go on
                    logger.exception("shared job heartbeat failed")


_heartbeat = _Heartbeat()


class Jobs:
    """job_id -> its status. This process's own jobs are read here; the others', in Redis."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self._lock = threading.Lock()  # what goes to Redis goes in order: "running" never after "done"
        self._own: dict[str, dict] = {}

    def __setitem__(self, job_id: str, job: dict) -> None:
        with self._lock:
            self._own[job_id] = job
            self._share(job_id)

    def update(self, job_id: str, **fields: Any) -> None:
        with self._lock:
            self._own[job_id].update(fields)
            self._share(job_id)

    def get(self, job_id: str) -> Optional[dict]:
        own = self._own.get(job_id)
        if own is not None:
            return own
        raw = shared_store.run(lambda c: c.get(_name(self.kind, job_id)), None)
        return _loads(raw) if raw else None

    def __getitem__(self, job_id: str) -> dict:
        job = self.get(job_id)
        if job is None:
            raise KeyError(job_id)
        return job

    def values(self) -> Iterator[dict]:
        """This process's jobs."""
        return iter(list(self._own.values()))

    def _share(self, job_id: str) -> None:
        name, job = _name(self.kind, job_id), self._own[job_id]
        finished = job["status"] in ("completed", "failed")
        if shared_store.enabled():
            shared_store.run(lambda c: c.set(name, _dumps(job), ex=JOB_TTL_SECONDS if finished else LEASE_SECONDS), None)
        if finished:
            _heartbeat.remove(name)
        elif shared_store.configured():
            _heartbeat.add(name, lambda: self._beat(job_id))

    def _beat(self, job_id: str) -> None:
        with self._lock:
            self._share(job_id)


class Turns:
    """Work only one process does at a time, by key. While Redis is away, one per process."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self._lock = threading.Lock()
        self._mine: dict[Hashable, str] = {}

    def claim(self, key: Hashable) -> bool:
        """True when the work is ours to do; `release` it afterwards."""
        name, token = _name(self.kind, key), secrets.token_hex(8)
        with self._lock:
            if key in self._mine:
                return False
            if shared_store.run(lambda c: bool(c.set(name, token, nx=True, ex=LEASE_SECONDS)), None) is False:
                return False
            self._mine[key] = token
            if shared_store.configured():
                _heartbeat.add(name, lambda: self._beat(key))
            return True

    def taken(self, key: Hashable) -> bool:
        return key in self._mine or shared_store.run(lambda c: bool(c.exists(_name(self.kind, key))), False)

    def release(self, key: Hashable) -> None:
        name = _name(self.kind, key)
        with self._lock:
            token = self._mine.pop(key, None)
            _heartbeat.remove(name)
            if token is not None:
                shared_store.run(lambda c: c.delete(name) if c.get(name) == token.encode() else None, None)

    def _beat(self, key: Hashable) -> None:
        name = _name(self.kind, key)
        with self._lock:
            token = self._mine.get(key)
            if token is None:
                return

            def again(c: Any) -> None:
                if c.get(name) in (None, token.encode()):  # None: Redis was away longer than the lease
                    c.set(name, token, ex=LEASE_SECONDS)
            shared_store.run(again, None)


class Notes:
    """key -> a small dict, the last one written by any process."""

    def __init__(self, kind: str, ttl: int = NOTE_TTL_SECONDS) -> None:
        self.kind, self.ttl = kind, ttl
        self._here: dict[Hashable, tuple[dict, bool]] = {}  # the value, and whether Redis has it too

    def __setitem__(self, key: Hashable, value: dict) -> None:
        shared = shared_store.run(lambda c: bool(c.set(_name(self.kind, key), _dumps(value), ex=self.ttl)), False)
        self._here[key] = (value, shared)

    def get(self, key: Hashable) -> Optional[dict]:
        raw = shared_store.run(lambda c: c.get(_name(self.kind, key)), _UNREACHABLE) if shared_store.enabled() else _UNREACHABLE
        if raw is not _UNREACHABLE and raw:
            return _loads(raw)
        here, shared = self._here.get(key, (None, False))
        # Known to Redis once and no longer there: another process withdrew it.
        return None if shared and raw is None else here

    def __getitem__(self, key: Hashable) -> dict:
        value = self.get(key)
        if value is None:
            raise KeyError(key)
        return value

    def pop(self, key: Hashable, default: Any = None) -> Any:
        value = self.get(key)
        self._here.pop(key, None)
        shared_store.run(lambda c: c.delete(_name(self.kind, key)), None)
        return default if value is None else value
