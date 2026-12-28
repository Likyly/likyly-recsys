"""The free audit's jobs and the queue in front of its browser.

An audit runs in a thread of its own (AuditJob). Most audits read the HTML only and take a few
seconds. Those whose recommendation blocks are drawn by JavaScript also open up to three pages in
the audit's browser (renderer/), which shows one page at a time. BrowserQueue lends that browser
to one audit at a time, for all its pages in a row: each report is read the same way whatever else
runs, and the visitors behind see their place in the line.

A job lives in the process that runs it, with the browser next to that process and its queue. The
visitor's page may ask any other process of the API: JobBoard keeps a copy of each job in Redis
(shared_store.py) and learns from there that the page still asks. Without Redis everything stays in
memory. A restart drops the jobs still running (the visitor's page says so and offers to start
again); finished reports are in the database anyway.
"""
import hashlib
import json
import secrets
import threading
import time
import zlib
from typing import Any, Callable, Optional

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import shared_store

MAX_WAITING = 3  # audits waiting for the browser; one more gets a report read from the HTML
MAX_WAIT_SECONDS = 180  # never wait longer than this for the browser
ABANDONED_AFTER_SECONDS = 30  # a waiting audit whose page stopped asking leaves the line
TYPICAL_HOLD_SECONDS = 35.0  # an audit's three pages in the browser, before any is measured
JOB_TTL_SECONDS = 15 * 60  # a finished job answers its page this long
MAX_JOBS = 2000
SHARE_EVERY_SECONDS = 0.5  # how old the copy of a running job may be
RUNNING_TTL_SECONDS = 30  # that copy goes when the process running the job stops
_AUDIT = shared_store.PREFIX + "audit:"


class AuditJob:
    """One audit, as its page follows it: running, waiting for the browser (with its place in the
    line), then done (the report) or failed (the reason)."""

    def __init__(self, visitor: str = ""):
        self.id = secrets.token_urlsafe(16)
        self.visitor = visitor
        self.status = "running"  # running | waiting | done | failed
        self.ahead = 0  # audits before this one in front of the browser
        self.wait_seconds = 0
        self.report: Optional[dict[str, Any]] = None
        self.detail = ""
        self.blocked = False
        self.created = time.monotonic()
        self.last_seen = self.created
        self.finished_at: Optional[float] = None
        self.asked_elsewhere: Any = None  # the last count of the page's questions to other processes
        self.changed = threading.Event()  # set once there is an outcome

    @property
    def finished(self) -> bool:
        return self.status in ("done", "failed")

    def seen(self) -> None:
        self.last_seen = time.monotonic()

    def done(self, report: dict[str, Any]) -> None:
        self.report, self.status, self.finished_at = report, "done", time.monotonic()
        self.changed.set()

    def fail(self, detail: str, blocked: bool = False) -> None:
        self.detail, self.blocked, self.status, self.finished_at = detail, blocked, "failed", time.monotonic()
        self.changed.set()

    def public(self) -> dict[str, Any]:
        body: dict[str, Any] = {"job": self.id, "status": self.status}
        if self.status == "waiting":
            body.update(ahead=self.ahead, wait_seconds=self.wait_seconds)
        elif self.status == "done":
            body["report"] = self.report
        elif self.status == "failed":
            body.update(detail=self.detail, blocked=self.blocked)
        return body


class BrowserQueue:
    """First come, first served: one audit holds the browser, up to MAX_WAITING wait their turn.
    `acquire` answers False (the audit then reads the HTML only) when the line is full, when the
    wait would pass MAX_WAIT_SECONDS, or when the visitor left (their page stopped asking)."""

    def __init__(self):
        self.cond = threading.Condition()
        self.holder: Optional[AuditJob] = None
        self.since = 0.0
        self.waiting: list[AuditJob] = []
        self.typical = TYPICAL_HOLD_SECONDS

    def _estimate(self, index: int) -> int:
        """Seconds before the audit at `index` in the line gets the browser."""
        left = max(3.0, self.typical - (time.monotonic() - self.since)) if self.holder else 0.0
        return int(round(left + index * self.typical))

    def _place(self) -> None:
        for index, job in enumerate(self.waiting):
            job.ahead = index + (1 if self.holder else 0)
            job.wait_seconds = self._estimate(index)

    def acquire(self, job: AuditJob, max_wait: float = MAX_WAIT_SECONDS) -> bool:
        with self.cond:
            if self.holder is None and not self.waiting:
                self.holder, self.since = job, time.monotonic()
                return True
            if len(self.waiting) >= MAX_WAITING:
                return False
            self.waiting.append(job)
            job.status = "waiting"
            self._place()
            start = time.monotonic()
            try:
                while self.holder is not None or self.waiting[0] is not job:
                    now = time.monotonic()
                    if now - start > max_wait or now - job.last_seen > ABANDONED_AFTER_SECONDS:
                        return False
                    self.cond.wait(1.0)
                    self._place()
                self.holder, self.since = job, time.monotonic()
                return True
            finally:
                if job in self.waiting:
                    self.waiting.remove(job)
                    self._place()
                    self.cond.notify_all()
                job.status, job.ahead, job.wait_seconds = "running", 0, 0

    def release(self, job: AuditJob) -> None:
        with self.cond:
            if self.holder is not job:
                return
            held = time.monotonic() - self.since
            self.typical = 0.7 * self.typical + 0.3 * min(max(held, 5.0), 90.0)
            self.holder = None
            self._place()
            self.cond.notify_all()

    def reset(self) -> None:
        with self.cond:
            self.holder, self.waiting, self.typical = None, [], TYPICAL_HOLD_SECONDS
            self.cond.notify_all()


class SharedJob:
    """A job another process runs, as its copy in Redis says."""

    def __init__(self, job_id: str, state: dict[str, Any]):
        self.id = job_id
        self.state = state

    def seen(self) -> None:
        shared_store.run(lambda c: c.pipeline().incr(f"{_AUDIT}seen:{self.id}").expire(f"{_AUDIT}seen:{self.id}", 60).execute(), None)

    def public(self) -> dict[str, Any]:
        return self.state


class JobBoard:
    """The jobs the visitors' pages follow, kept JOB_TTL_SECONDS after they finish."""

    def __init__(self):
        self.lock = threading.Lock()
        self.jobs: dict[str, AuditJob] = {}

    def start(self, job: AuditJob, work: Callable[[], None]) -> None:
        with self.lock:
            now = time.monotonic()
            self.jobs = {k: j for k, j in self.jobs.items() if not j.finished_at or now - j.finished_at < JOB_TTL_SECONDS}
            if len(self.jobs) >= MAX_JOBS:  # never grows without bound: the oldest finished go first
                for key in sorted((k for k, j in self.jobs.items() if j.finished), key=lambda k: self.jobs[k].created)[: len(self.jobs) // 4]:
                    del self.jobs[key]
            self.jobs[job.id] = job
        worker = threading.Thread(target=work, name=f"audit-{job.id[:6]}", daemon=True)
        if shared_store.enabled():
            self._share(job)
            threading.Thread(target=self._keep_sharing, args=(job, worker), name=f"audit-share-{job.id[:6]}", daemon=True).start()
        worker.start()

    def get(self, job_id: str) -> Optional[AuditJob | SharedJob]:
        with self.lock:
            job = self.jobs.get(job_id)
        if job is not None:
            return job
        raw = shared_store.run(lambda c: c.get(f"{_AUDIT}job:{job_id}"), None)
        return SharedJob(job_id, json.loads(raw)) if raw else None

    def running_for(self, visitor: str) -> int:
        with self.lock:
            here = sum(1 for j in self.jobs.values() if j.visitor == visitor and not j.finished)
        # Every process's, this one's included.
        return max(here, shared_store.run(lambda c: c.zcount(f"{_AUDIT}running:{visitor}", time.time(), "+inf"), 0))

    def reset(self) -> None:
        with self.lock:
            self.jobs.clear()

    def _share(self, job: AuditJob) -> None:
        """Copies the job to Redis, and reads there whether its page asked since the last time."""
        running = f"{_AUDIT}running:{job.visitor}"
        finished = job.finished
        ttl = JOB_TTL_SECONDS if finished else RUNNING_TTL_SECONDS

        def go(c: Any) -> Any:
            pipe = c.pipeline()
            pipe.set(f"{_AUDIT}job:{job.id}", json.dumps(job.public()), ex=ttl)
            if finished:
                pipe.zrem(running, job.id)
            else:
                pipe.zremrangebyscore(running, "-inf", time.time())
                pipe.zadd(running, {job.id: time.time() + RUNNING_TTL_SECONDS})
                pipe.expire(running, RUNNING_TTL_SECONDS)
            pipe.get(f"{_AUDIT}seen:{job.id}")
            return pipe.execute()[-1]

        asked = shared_store.run(go, None)
        if asked is not None and asked != job.asked_elsewhere:
            job.asked_elsewhere = asked
            job.seen()

    def _keep_sharing(self, job: AuditJob, worker: threading.Thread) -> None:
        """One thread per job writes its copies, so "running" never lands after "done"."""
        while not job.finished:
            job.changed.wait(SHARE_EVERY_SECONDS)
            stopped = worker.ident is not None and not worker.is_alive()
            if stopped and not job.finished:
                return  # no outcome will come: the copy goes on its own
            self._share(job)
        self._share(job)


class PageStore:
    """Pages the visitor's browser sent through the bookmarklet, kept until the audit page picks
    them up (once), for PAGE_TTL_SECONDS at most and MAX_TOTAL_CHARS in all. In Redis when there is
    one - the audit page may reach another process - encrypted with a key made from the page's id,
    which only the visitor holds: what Redis writes to its disk can't be read. Else in memory."""

    PAGE_TTL_SECONDS = 15 * 60
    MAX_TOTAL_CHARS = 40 * 1024 * 1024
    _INDEX = f"{_AUDIT}pages"

    def __init__(self):
        self.pages: dict[str, tuple[float, str, str]] = {}

    def _expire(self) -> None:
        now = time.monotonic()
        self.pages = {k: v for k, v in self.pages.items() if now - v[0] < self.PAGE_TTL_SECONDS}

    @staticmethod
    def _locker(page_id: str) -> tuple[str, bytes]:
        """Where the page is in Redis, and its key: neither tells the id nor the other."""
        name = hashlib.sha256(b"name:" + page_id.encode()).hexdigest()[:32]
        return f"{_AUDIT}page:{name}", hashlib.sha256(b"key:" + page_id.encode()).digest()

    def put(self, url: str, html_text: str) -> Optional[str]:
        page_id = secrets.token_urlsafe(16)
        shared = self._put_shared(page_id, url, html_text) if shared_store.enabled() else None
        if shared is not None:
            return page_id if shared else None
        self._expire()
        if sum(len(v[2]) for v in self.pages.values()) + len(html_text) > self.MAX_TOTAL_CHARS:
            return None
        self.pages[page_id] = (time.monotonic(), url, html_text)
        return page_id

    def _put_shared(self, page_id: str, url: str, html_text: str) -> Optional[bool]:
        """False: no room left. None: Redis didn't answer."""
        name, key = self._locker(page_id)
        plain = zlib.compress(json.dumps([url, html_text]).encode(), 1)
        nonce = secrets.token_bytes(12)
        sealed = nonce + AESGCM(key).encrypt(nonce, plain, None)
        member = f"{name}|{len(sealed)}"

        def go(c: Any) -> bool:
            c.zremrangebyscore(self._INDEX, "-inf", time.time())
            waiting = sum(int(m.rsplit(b"|", 1)[1]) for m in c.zrange(self._INDEX, 0, -1))
            if waiting + len(sealed) > self.MAX_TOTAL_CHARS:
                return False
            pipe = c.pipeline()
            pipe.set(name, sealed, ex=self.PAGE_TTL_SECONDS)
            pipe.zadd(self._INDEX, {member: time.time() + self.PAGE_TTL_SECONDS})
            pipe.expire(self._INDEX, self.PAGE_TTL_SECONDS)
            pipe.execute()
            return True
        return shared_store.run(go, None)

    def take(self, page_id: str) -> Optional[tuple[str, str]]:
        self._expire()
        entry = self.pages.pop(page_id, None)
        if entry is not None:
            return entry[1], entry[2]
        name, key = self._locker(page_id)

        def go(c: Any) -> Optional[bytes]:
            sealed, _ = c.pipeline().get(name).delete(name).execute()
            if sealed is not None:
                c.zrem(self._INDEX, f"{name}|{len(sealed)}")
            return sealed
        sealed = shared_store.run(go, None)
        if sealed is None:
            return None
        url, html_text = json.loads(zlib.decompress(AESGCM(key).decrypt(sealed[:12], sealed[12:], None)))
        return url, html_text

    def reset(self) -> None:
        self.pages.clear()
