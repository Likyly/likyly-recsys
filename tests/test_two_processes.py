"""The API on two servers: two real processes sharing PostgreSQL and Redis, not a disk nor memory.
Whatever one does, the other knows: trainings, audits, models, uploaded files; and the work the API
does on its own is done by one of them.

Redis: TEST_REDIS_URL (emptied), else fakeredis over TCP."""
import json
import os
import random
import subprocess
import sys
import threading
import time
import uuid
from datetime import timedelta
from pathlib import Path

import fakeredis
import fakeredis._tcp_server as fake_tcp
import pytest
import redis
from fastapi import BackgroundTasks
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

import audit_followup
import audit_jobs
import connectors.csv_file
import db
import hot_cache
import modelData
import rec_cache
import retention
import shared_files
import shared_jobs
import shared_store
import site_audits
from conftest import CATALOG, Q, TEST_DATABASE_URL, make_tenant
from test_site_audit import WOO_HOME, WOO_PRODUCT, audits, fake_fetch, follow, run_audit  # noqa: F401 - `audits` is a fixture
from test_site_audit_admin import _lead

LEASE = 3  # seconds, instead of a minute


class _Reader(fake_tcp.Reader):
    """fakeredis 2.26 strips the spaces at the ends of a value, which corrupts binary ones."""

    def load(self):
        line = self.reader.readline().strip()
        if line[:1] == b"$":
            return None if line == b"$-1" else self.reader.read(int(line[1:]) + 2)[:-2]
        return self.load_array(int(line[1:])) if line[:1] == b"*" else None


@pytest.fixture(scope="module")
def redis_url():
    if os.environ.get("TEST_REDIS_URL"):
        yield os.environ["TEST_REDIS_URL"]
        return
    patch = pytest.MonkeyPatch()
    patch.setattr(fake_tcp, "Reader", _Reader)
    server = fakeredis.TcpFakeServer(("127.0.0.1", 0))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"redis://127.0.0.1:{server.server_address[1]}/0"
    server.shutdown()
    patch.undo()


class Peer:
    def __init__(self, url: str, disk: Path):
        self.process = subprocess.Popen(
            [sys.executable, str(Path(__file__).with_name("peer.py"))], text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            env={**os.environ, "DATABASE_URL": TEST_DATABASE_URL, "REDIS_URL": url, "PEER_DISK": str(disk)},
        )
        assert self._answer() == {"ready": True}
        self(f"import shared_jobs; shared_jobs.LEASE_SECONDS, shared_jobs.BEAT_SECONDS = {LEASE}, 0.5")

    def _answer(self) -> dict:
        line = self.process.stdout.readline()
        assert line, "the other process stopped"
        return json.loads(line)

    def start(self, code: str) -> None:
        self.process.stdin.write(json.dumps(code) + "\n")
        self.process.stdin.flush()

    def wait(self):
        answer = self._answer()
        assert "error" not in answer, answer["error"]
        return answer["result"]

    def __call__(self, code: str):
        self.start(code)
        return self.wait()

    def stop(self) -> None:
        self.process.kill()
        self.process.wait()


@pytest.fixture(scope="module")
def _peer(redis_url, tmp_path_factory):
    running = Peer(redis_url, tmp_path_factory.mktemp("peer"))
    yield running
    running.stop()


@pytest.fixture
def store(redis_url, monkeypatch):
    """This process too uses that Redis, empty."""
    client = redis.Redis.from_url(redis_url, socket_timeout=2)
    client.flushall()
    shared_store.use(client)
    rec_cache.clear()
    monkeypatch.setattr(shared_jobs, "LEASE_SECONDS", LEASE)
    monkeypatch.setattr(shared_jobs, "BEAT_SECONDS", 0.5)
    shared_files._missing.clear()
    yield client
    shared_store.use(None)


@pytest.fixture
def peer(_peer, store):
    return _peer


def until(condition, seconds=10.0):
    end = time.monotonic() + seconds
    while not (value := condition()):
        assert time.monotonic() < end, "timed out"
        time.sleep(0.05)
    return value


# ---------------------------------------------------------------------------- trainings

SLOW_TRAINING = """
import threading, time
go = threading.Event()
def slow(*a, **k):
    go.wait(20)
    return {"version_id": 7, "precision_at_k": 0.5, "promoted": True, "previous_precision_at_k": None}
app.train_and_maybe_promote_model = slow
"""


def queued(client_id):
    return (f'{{"job_id": "JOB", "client_id": {client_id}, "status": "queued", "data_product_type": "shop", "detail": None,'
            ' "version_id": None, "precision_at_k": None, "promoted": None}')


def test_a_training_is_followed_from_the_other_process(http, tenant, peer):
    job_id, path = uuid.uuid4().hex, "/generateModel/status/"
    peer(SLOW_TRAINING + f"""
app.GENERATE_MODEL_JOBS["{job_id}"] = {queued(tenant.client_id).replace("JOB", job_id)}
threading.Thread(target=app.run_generate_model_job, args=("{job_id}", {tenant.client_id}, "shop"), daemon=True).start()""")
    seen = until(lambda: (r := http.get(path + job_id, headers=tenant.secret).json()).get("status") == "running" and r)
    assert seen["job_id"] == job_id
    time.sleep(LEASE + 0.5)  # longer than a lease: still said, so still there
    assert http.get(path + job_id, headers=tenant.secret).json()["status"] == "running"
    assert http.get(path + job_id, headers=make_tenant().secret).status_code == 404
    peer("go.set()")
    done = until(lambda: (r := http.get(path + job_id, headers=tenant.secret).json())["status"] == "completed" and r)
    assert done["version_id"] == 7 and done["promoted"] is True


def test_a_catalog_is_trained_by_one_process_at_a_time(api, tenant, peer, monkeypatch):
    monkeypatch.setattr(api, "AUTO_RETRAIN_INTERACTION_THRESHOLD", 1)
    monkeypatch.setattr(api, "count_interactions_since", lambda *_: 60)
    key = (tenant.client_id, "shop")
    assert peer(f"result = app._trainings.claim({key!r})") is True
    time.sleep(LEASE + 0.5)  # kept as long as the other works
    tasks = BackgroundTasks()
    api.maybe_trigger_auto_retrain(*key, tasks)
    assert tasks.tasks == []
    peer(f"app._trainings.release({key!r})")
    api.maybe_trigger_auto_retrain(*key, tasks)
    assert len(tasks.tasks) == 1
    assert peer(f"result = app._trainings.taken({key!r}), app._trainings.claim({key!r})") == [True, False]
    api._trainings.release(key)
    assert peer(f"result = app._trainings.taken({key!r})") is False


def test_both_at_the_same_moment_train_once(api, tenant, peer, monkeypatch):
    for n in range(10):
        key = (tenant.client_id, f"catalog-{n}")
        at = time.time() + 0.15
        peer.start(f"import time\nwhile time.time() < {at}: pass\nresult = app._trainings.claim({key!r})")
        while time.time() < at:
            pass
        ours = api._trainings.claim(key)
        assert sorted([ours, peer.wait()]) == [False, True]
        api._trainings.release(key)
        peer(f"app._trainings.release({key!r})")


def test_a_training_the_other_process_has_just_done_is_not_done_again(api, tenant, store, monkeypatch):
    monkeypatch.setattr(api, "AUTO_RETRAIN_INTERACTION_THRESHOLD", 1)
    monkeypatch.setattr(api, "count_interactions_since", lambda *_: 60)
    versions = iter([None, {"id": 9, "trained_at": db.utcnow()}])  # what we counted from, then what there is now
    monkeypatch.setattr(api, "get_latest_model_version", lambda *_: next(versions))
    tasks = BackgroundTasks()
    api.maybe_trigger_auto_retrain(tenant.client_id, "shop", tasks)
    assert tasks.tasks == [] and not api._trainings.taken((tenant.client_id, "shop"))


def test_a_process_that_stops_leaves_nothing_running(api, http, tenant, store, redis_url, tmp_path):
    other = Peer(redis_url, tmp_path)
    job_id, key = uuid.uuid4().hex, (tenant.client_id, "shop")
    other(f"""
app._trainings.claim({key!r})
app.GENERATE_MODEL_JOBS["{job_id}"] = {queued(tenant.client_id).replace("JOB", job_id)}""")
    assert api._trainings.taken(key)
    assert http.get(f"/generateModel/status/{job_id}", headers=tenant.secret).json()["status"] == "queued"
    other.stop()
    until(lambda: not api._trainings.taken(key), LEASE + 3)
    until(lambda: http.get(f"/generateModel/status/{job_id}", headers=tenant.secret).status_code == 404, LEASE + 3)
    assert api._trainings.claim(key)
    api._trainings.release(key)


def test_why_a_retrain_was_put_off_is_told_by_every_process(api, tenant, peer):
    key = (tenant.client_id, "shop")
    peer(f'import db; app._auto_retrain_skips[{key!r}] = {{"skipped_at": db.utcnow(), "plan": "pro", "limit": 5, "waiting": 60, "reason": "Pro plan limit reached"}}')
    status = api.build_model_status(tenant.client_id, "shop")
    assert "Pro plan limit reached" in json.dumps(status, default=str)
    api._auto_retrain_skips.pop(key, None)
    assert peer(f"result = app._auto_retrain_skips.get({key!r})") is None


# ---------------------------------------------------------------------------- audits

AUDIT = f"""
import time
import audit_jobs, site_audit, site_audits
pages = {{"https://boutique.example/produit/chaussure-trail/": (200, {WOO_PRODUCT!r}), "https://boutique.example/": (200, {WOO_HOME!r})}}
def fetch(url):
    status, body = pages.get(url, (404, ""))
    return site_audit.Page(url=url, status=status, text=body, content_type="text/html" if body else "")
def _run(url, provided=None, source="robot", job=None):
    site_audits.browser_queue.acquire(job)
    site_audits.browser_queue.release(job)
    return site_audit.run_audit(url, fetch, provided=provided, source=source)
site_audits._run = _run
site_audits.SYNC_WAIT_SECONDS = 0.2
holder = audit_jobs.AuditJob()
"""


def test_an_audit_is_followed_from_the_other_process(http, audits, peer, monkeypatch):  # noqa: F811
    monkeypatch.setattr(audit_jobs, "ABANDONED_AFTER_SECONDS", 2)
    started = peer(AUDIT + f"""
audit_jobs.ABANDONED_AFTER_SECONDS = 2
site_audits.browser_queue.acquire(holder)
r = http.post("/audits", json={{"url": "boutique.example/produit/chaussure-trail/"}}, headers={audits["headers"]!r})
result = [r.status_code, r.json()]""")
    assert started[0] == 202, started
    job_id = started[1]["job"]
    waiting = follow(http, job_id, lambda s: s["status"] == "waiting")
    assert waiting["ahead"] == 1 and waiting["wait_seconds"] > 0
    end = time.monotonic() + 3.5  # its page only asks here: the process running it must know
    while time.monotonic() < end:
        assert http.get(f"/audits/jobs/{job_id}").json()["status"] == "waiting"
        time.sleep(0.2)
    peer("site_audits.browser_queue.release(holder)")
    done = follow(http, job_id, lambda s: s["status"] == "done")
    assert done["report"]["token"] and done["report"]["score"] is not None
    assert http.get(f"/audits/{done['report']['token']}").status_code == 200


def test_the_audits_running_elsewhere_count_for_the_visitor(http, audits, peer, monkeypatch):  # noqa: F811
    monkeypatch.setattr(site_audits, "JOBS_PER_VISITOR", 1)
    body = {"url": "boutique.example/produit/chaussure-trail/"}
    peer(AUDIT + f"site_audits.browser_queue.acquire(holder); http.post('/audits', json={body!r}, headers={audits['headers']!r})")
    refused = http.post("/audits", json=body, headers=audits["headers"])
    assert refused.status_code == 429 and "déjà en cours" in refused.json()["detail"]
    peer("site_audits.browser_queue.release(holder)")
    until(lambda: http.post("/audits", json=body, headers=audits["headers"]).status_code == 201)


def test_a_page_sent_to_one_process_is_audited_by_the_other_once(http, audits, peer, store):  # noqa: F811
    page = WOO_PRODUCT.replace("</body>", "<p>Bonjour Camille Martin</p></body>")
    sent = http.post("/audits/page", data={"url": "https://boutique.example/produit/chaussure-trail/", "html": page}, headers=audits["headers"], follow_redirects=False)
    page_id = sent.headers["location"].split("page=")[1]
    kept = b"".join(store.get(k) or b"" for k in store.scan_iter("likyly:audit:page:*"))
    names = b" ".join(store.scan_iter("*"))
    assert kept and b"Camille" not in kept and page_id.encode() not in names  # unreadable without the visitor's link
    code = f'r = http.post("/audits", json={{"page_id": "{page_id}"}}, headers={audits["headers"]!r}); result = [r.status_code, r.json().get("source")]'
    assert peer(AUDIT + "site_audits.SYNC_WAIT_SECONDS = 8\n" + code) == [201, "browser"]
    assert peer(code)[0] == 410
    assert http.post("/audits", json={"page_id": page_id}, headers=audits["headers"]).status_code == 410
    assert list(store.scan_iter("likyly:audit:page:*")) == [] and store.zcard("likyly:audit:pages") == 0


def test_the_pages_sent_never_fill_redis(store, monkeypatch):
    pages = audit_jobs.PageStore()
    monkeypatch.setattr(pages, "MAX_TOTAL_CHARS", 500)
    noise = "".join(random.Random(1).choices("abcdefghijklmnopqrstuvwxyz0123456789", k=400))
    first = pages.put("https://a.example/", noise)
    assert first and pages.put("https://a.example/", noise) is None
    assert pages.take(first) == ("https://a.example/", noise)
    assert pages.put("https://a.example/", noise)


# ---------------------------------------------------------------------------- files

def train(peer, tenant):
    return peer(f"""
import modelData
modelData._versioned_model_path = lambda t, c, v: str(disk / f"{{t}}_{{c}}_v{{v}}.npz")
r = modelData.train_and_maybe_promote_model("{CATALOG}", client_id={tenant.client_id}, factors=4, regularization=1.0, iterations=2)
result = [r["version_id"], r["promoted"], modelData._versioned_model_path("{CATALOG}", {tenant.client_id}, r["version_id"])]""")


def test_a_model_trained_by_one_is_served_by_the_other(http, seeded, peer, monkeypatch):
    events = [{"event_type": "purchase", "user_id": f"user_{u}", "item_id": item}
              for u in range(10) for item in (["SKU-NIKE-001", "SKU-ADIDAS-007", "SKU-ASICS-003"] if u < 5 else ["SKU-CONVERSE-002", "SKU-VANS-004"])]
    assert http.post("/events/batch", params=Q, headers=seeded.public, json={"events": events}).status_code == 200
    db.write_waiting_events()
    assert modelData.model_available(seeded.client_id, CATALOG) is False
    version, promoted, path = train(peer, seeded)
    assert promoted
    trained = Path(path).read_bytes()
    Path(path).unlink()  # the other server's disk is not this one's
    assert modelData.model_available(seeded.client_id, CATALOG) is True
    assert Path(path).read_bytes() == trained and modelData.load_model(CATALOG, seeded.client_id) is not None
    # Asked for once: from now on it is read here.
    monkeypatch.setattr(shared_files, "_take", lambda *a, **k: pytest.fail("fetched again"))
    assert modelData.model_available(seeded.client_id, CATALOG) is True
    # The one in production and the one before it are kept, no more.
    later = [train(peer, seeded)[0] for _ in range(2)]
    with db.SessionLocal() as session:
        kept = {row.ref_id for row in session.query(db.StoredFileModel.ref_id).filter_by(client_id=seeded.client_id, kind="model")}
        active = db.get_active_model_version(seeded.client_id, CATALOG)["id"]
    assert active in kept and len(kept) <= shared_files.KEPT_MODELS and kept <= {version, *later}
    assert db.delete_client(seeded.client_id)


def test_a_model_nobody_has_is_not_asked_for_at_every_call(tenant, store, monkeypatch):
    version = db.record_model_version(tenant.client_id, "shop", "/nowhere/v1.npz", 4, 1.0, 2)
    db.promote_model_version(version, tenant.client_id, "shop")
    asked = []
    take = shared_files._take
    monkeypatch.setattr(shared_files, "_take", lambda *a, **k: asked.append(a) or take(*a, **k))
    assert [modelData.model_available(tenant.client_id, "shop") for _ in range(3)] == [False] * 3
    assert len(asked) == 1


def test_the_models_trained_before_are_shared_at_the_start(tenant, store, tmp_path):
    path = tmp_path / "v1.npz"
    path.write_bytes(b"a model")
    version = db.record_model_version(tenant.client_id, "shop", str(path), 4, 1.0, 2)
    db.promote_model_version(version, tenant.client_id, "shop")
    assert shared_files.share_active_models() >= 1
    path.unlink()
    assert modelData.model_available(tenant.client_id, "shop") and path.read_bytes() == b"a model"


def test_a_file_uploaded_to_one_is_read_by_the_other(http, tenant, peer, tmp_path, monkeypatch):
    monkeypatch.setattr(connectors.csv_file, "UPLOADS_DIR", str(tmp_path / "uploads"))
    source = http.post("/data-sources", headers=tenant.secret, json={"name": "file", "type": "csv_upload", "product_type": "shop"}).json()["id"]
    upload = 'r = http.post("/data-sources/{0}/upload", headers={1!r}, files={{"file": ("c.csv", {2!r}, "text/csv")}}); result = r.status_code'
    assert peer(upload.format(source, tenant.secret, b"id,title\n1,Lamp\n")) == 200

    def titles():
        r = http.post(f"/data-sources/{source}/preview", headers=tenant.secret, json={})
        assert r.status_code == 200, r.text
        return [row["title"] for row in r.json()["sample"]]
    assert titles() == ["Lamp"]
    assert peer(upload.format(source, tenant.secret, b"id,title\n1,Lamp\n2,Chair\n")) == 200
    assert titles() == ["Lamp", "Chair"]  # not the copy already on this disk
    assert http.delete(f"/data-sources/{source}", headers=tenant.secret).status_code == 200
    with db.SessionLocal() as session:
        assert session.query(db.StoredFileModel).filter_by(kind="upload", ref_id=source).count() == 0


# ---------------------------------------------------------------------------- the API's own work

def test_a_follow_up_leaves_once(peer, monkeypatch):
    emails = [f"two-{uuid.uuid4().hex[:8]}@boutique.example" for _ in range(4)]
    for email in emails:
        _lead(email)
        _lead(email)  # two audits, one address: one mail
    sent = []
    settings = {"sender": "noreply@likyly.test"}

    def slowly(message, _settings):
        time.sleep(0.1)
        sent.append(message["To"])
    monkeypatch.setattr(audit_followup, "deliver", slowly)
    monkeypatch.setattr(audit_followup, "smtp_settings", lambda: settings)
    monkeypatch.setattr(audit_followup, "FOLLOWUP_SINCE", None)
    peer.start(f"""
import time, audit_followup
theirs = []
audit_followup.deliver = lambda message, settings: (time.sleep(0.1), theirs.append(message["To"]))
audit_followup.smtp_settings = lambda: {settings!r}
audit_followup.FOLLOWUP_SINCE = None
for _ in range(30):
    audit_followup.run_due(); time.sleep(0.05)
result = theirs""")
    for _ in range(30):
        audit_followup.run_due()
        time.sleep(0.05)
    both = [to for to in sent + peer.wait() if to in emails]
    assert sorted(both) == sorted(emails)


def test_without_the_lock_a_follow_up_is_still_claimed_by_one():
    email = f"claim-{uuid.uuid4().hex[:8]}@boutique.example"
    token = _lead(email)
    assert db.claim_site_audit_followup(token) is True
    assert db.claim_site_audit_followup(token) is False
    assert db.site_audit_followup_sent_to(email)
    # The API stopped there: it may have left, so it is closed, not sent again.
    assert db.close_interrupted_site_audit_followups(before=db.utcnow() + timedelta(seconds=1)) >= 1
    assert db.get_site_audit(token)["followup_status"] == "failed"


def test_the_daily_purge_is_done_once(peer):
    with db.engine.begin() as conn:
        conn.exec_driver_sql("DELETE FROM retention_runs")
    at = time.time() + 0.5
    code = """
import time, retention
while time.time() < {at}: pass
try:
    retention.execute_run(retention.start_run(retention.DAILY, only_if_due=True)["id"]); result = "ran"
except retention.PurgeAlreadyRunning:
    result = "left to the other"
""".format(at=at)
    peer.start(code)
    here: dict = {}
    exec(code, here)
    assert sorted([here["result"], peer.wait()]) == ["left to the other", "ran"]
    assert len(retention.list_runs()) == 1


def test_two_servers_can_start_together_on_an_empty_database(peer):
    name = f"two_{uuid.uuid4().hex[:8]}"
    url = make_url(TEST_DATABASE_URL).set(database=name).render_as_string(hide_password=False)
    with db.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.exec_driver_sql(f"CREATE DATABASE {name}")
    env = {**os.environ, "DATABASE_URL": url}
    path = str(Path(db.__file__).parent)
    try:
        with create_engine(url).begin() as conn:
            conn.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS vector")
        starting = [subprocess.Popen([sys.executable, "-c", "import db; db.init_db(); db.ensure_client_id(1, 'Demo')"], cwd=path, env=env, stderr=subprocess.PIPE, text=True) for _ in range(3)]
        for process in starting:
            said = process.communicate(timeout=120)[1]
            assert process.returncode == 0, said[-1500:]
    finally:
        with db.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.exec_driver_sql(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def test_one_process_at_a_time(peer):
    with db.one_process_at_a_time(1234567) as ours:
        assert ours and peer("import db\nwith db.one_process_at_a_time(1234567) as x: result = x") is False
    assert peer("with db.one_process_at_a_time(1234567) as x: result = x") is True


# ---------------------------------------------------------------------------- what is kept in memory

def test_what_another_process_changes_is_dropped_here(tenant, monkeypatch):
    client = fakeredis.FakeRedis()  # over TCP, fakeredis has no publish/subscribe
    if os.environ.get("TEST_REDIS_URL"):
        client = redis.Redis.from_url(os.environ["TEST_REDIS_URL"], socket_timeout=0.25)
    shared_store.use(client)
    stop = hot_cache.listen()
    try:
        until(lambda: client.pubsub_numsub(hot_cache.CHANNEL)[0][1] == 1)
        time.sleep(0.1)
        db.create_placement(tenant.client_id, "home", name="Home", context_type="home", product_type="shop", limit=4)
        assert db.get_placement(tenant.client_id, "home")["limit"] == 4
        assert hot_cache.peek(("placement", tenant.client_id, "home")) is not None
        # The other process writes, and says so.
        with db.engine.begin() as conn:
            conn.exec_driver_sql(f'UPDATE placements SET "limit" = 8 WHERE client_id = {tenant.client_id}')
        client.publish(hot_cache.CHANNEL, json.dumps({"from": "another", "prefix": ["placement", tenant.client_id, "home"]}))
        until(lambda: hot_cache.peek(("placement", tenant.client_id, "home")) is None, 3)
        assert db.get_placement(tenant.client_id, "home")["limit"] == 8
        client.publish(hot_cache.CHANNEL, json.dumps({"from": "another", "client": tenant.client_id}))
        until(lambda: hot_cache.peek(("placement", tenant.client_id, "home")) is None, 3)
    finally:
        stop.set()
        shared_store.use(None)


@pytest.mark.skipif(not os.environ.get("TEST_REDIS_URL"), reason="needs a real Redis (TEST_REDIS_URL)")
def test_a_change_reaches_the_other_process_at_once(tenant, peer):
    db.create_placement(tenant.client_id, "home", name="Home", context_type="home", product_type="shop", limit=4)
    look = f'result = (db.get_placement({tenant.client_id}, "home") or {{}}).get("limit")'
    peer("import db, hot_cache; stop = hot_cache.listen(); time.sleep(0.5)")
    assert peer(look) == 4
    db.update_placement(tenant.client_id, "home", limit=9)
    time.sleep(0.1)
    assert peer(look) == 9
    peer("stop.set()")


# ---------------------------------------------------------------------------- one process, no Redis

def test_without_redis_nothing_is_shared_nor_stored(tmp_path, monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    assert not shared_store.configured() and hot_cache.listen() is None and shared_files.start() is None
    path = tmp_path / "v1.npz"
    path.write_bytes(b"x")
    monkeypatch.setattr(shared_files, "SessionLocal", lambda: pytest.fail("the database was asked"))
    assert shared_files.share("model", 1, 1, str(path)) is False
    assert shared_files.available("model", 1, str(path)) and not shared_files.available("model", 2, str(tmp_path / "v2.npz"))
    shared_files.refresh("upload", 1, str(path))
    shared_files.prune_models(1, "shop")
    turns, jobs, notes = shared_jobs.Turns("t"), shared_jobs.Jobs("j"), shared_jobs.Notes("n")
    beats = set(shared_jobs._heartbeat._beats)  # left by the tests above
    assert turns.claim("a") and not turns.claim("a") and turns.taken("a") and not turns.taken("b")
    turns.release("a")
    assert turns.claim("a")
    jobs["1"] = {"status": "queued"}
    jobs.update("1", status="running")
    assert jobs["1"] == {"status": "running"} and jobs.get("2") is None
    notes[("a", 1)] = {"at": 1}
    assert notes[("a", 1)] == {"at": 1} and notes.pop(("a", 1)) == {"at": 1} and notes.get(("a", 1)) is None
    assert set(shared_jobs._heartbeat._beats) <= beats


def test_redis_away_for_a_moment_loses_nothing_of_this_process(store, monkeypatch):
    jobs, notes, turns = shared_jobs.Jobs("j"), shared_jobs.Notes("n"), shared_jobs.Turns("t")
    monkeypatch.setattr(shared_store, "run", lambda fn, default: default)
    jobs["1"] = {"status": "running"}
    notes["a"] = {"at": db.utcnow()}
    assert turns.claim("a") and not turns.claim("a")
    monkeypatch.undo()
    shared_store.use(store)
    assert jobs["1"]["status"] == "running" and notes["a"]["at"].tzinfo is not None
    jobs._beat("1")
    assert store.exists("likyly:j:1")  # said again as soon as Redis is back
    jobs.update("1", status="completed")
    turns.release("a")
