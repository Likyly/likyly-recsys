"""Redis behind the API (shared_store.py): recommendation answers shared by every process, a
signed-in visitor's own answer kept until they do something, the overloaded or failing API
serving a cheaper answer instead of making the store wait, the session's recently viewed list,
and the recommendation traces written in batches. Here on fakeredis; every other test runs
without Redis, which must keep working exactly as before."""
from datetime import datetime, timedelta, timezone

import fakeredis
import pytest

import db
import placement_service
import rec_cache
import rec_log_queue
import session_history
import shared_store
from conftest import CATALOG, Q
from test_placements import PDP_SLUG, create_pdp_placement

ANON = {"current_item_id": "SKU-NIKE-001", "session_id": "sess_a"}
SIGNED = {**ANON, "user_id": "user_42"}
SIGNALS = {"required": ["current_item_id"], "optional": ["session_id", "user_id"]}


@pytest.fixture(autouse=True)
def redis_store():
    store = fakeredis.FakeRedis()
    shared_store.use(store)
    rec_cache.clear()
    yield store
    shared_store.use(None)


@pytest.fixture(autouse=True)
def _free_plan(seeded):
    db.set_client_plan(seeded.client_id, db.PLAN_FREE)


def call(http, tenant, context):
    response = http.post(f"/placements/{PDP_SLUG}/recommend", headers=tenant.public, json={"context": context})
    assert response.status_code == 200, response.text
    return response


def ids(response):
    return [i["item_id"] for i in response.json()["items"]]


def test_anonymous_answers_live_in_redis_and_a_purge_empties_them(http, seeded, redis_store):
    create_pdp_placement(http, seeded, signals=SIGNALS)
    assert call(http, seeded, ANON).headers["X-Likyly-Cache"] == "MISS"
    assert call(http, seeded, {**ANON, "session_id": "sess_b"}).headers["X-Likyly-Cache"] == "HIT"
    assert any(k.startswith(f"likyly:rec:{seeded.client_id}:".encode()) for k in redis_store.keys("*"))
    stamp = http.get("/placements/cache/stamp", headers=seeded.secret).json()["stamp"]
    assert http.post("/placements/cache/purge", headers=seeded.secret, json={}).status_code == 200
    assert call(http, seeded, ANON).headers["X-Likyly-Cache"] == "MISS"
    assert http.get("/placements/cache/stamp", headers=seeded.secret).json()["stamp"] != stamp


def test_a_signed_in_visitor_is_served_again_until_they_do_something(http, seeded):
    create_pdp_placement(http, seeded, signals=SIGNALS)
    first = call(http, seeded, SIGNED)
    assert first.headers["X-Likyly-Cache"] == "BYPASS"
    again = call(http, seeded, SIGNED)
    assert again.headers["X-Likyly-Cache"] == "HIT"
    assert ids(again) == ids(first)
    assert again.json()["recommendation_id"] != first.json()["recommendation_id"]
    # Their answer is theirs: another signed-in visitor is computed.
    assert call(http, seeded, {**SIGNED, "user_id": "user_43"}).headers["X-Likyly-Cache"] == "BYPASS"
    # They add to cart: computed again at once.
    assert http.post("/events/add_to_cart", params=Q, headers=seeded.public, json={"user_id": "user_42", "item_id": "SKU-ADIDAS-007"}).status_code == 200
    assert call(http, seeded, SIGNED).headers["X-Likyly-Cache"] == "BYPASS"


def test_a_new_model_refreshes_personal_answers(http, seeded):
    create_pdp_placement(http, seeded, signals=SIGNALS)
    call(http, seeded, SIGNED)
    assert call(http, seeded, SIGNED).headers["X-Likyly-Cache"] == "HIT"
    db.promote_model_version(-1, seeded.client_id, CATALOG)  # no such version: only the bump matters here
    assert call(http, seeded, SIGNED).headers["X-Likyly-Cache"] == "BYPASS"


def test_overloaded_a_signed_in_visitor_gets_the_shared_answer(http, seeded, monkeypatch):
    create_pdp_placement(http, seeded, signals=SIGNALS)
    shared = call(http, seeded, ANON)  # what anonymous visitors of this product get
    monkeypatch.setattr(placement_service, "MAX_CONCURRENT_COMPUTE", 0)
    degraded = call(http, seeded, SIGNED)
    assert degraded.headers["X-Likyly-Cache"] == "DEGRADED"
    assert ids(degraded) == ids(shared)
    assert degraded.json()["recommendation_id"]
    # Nothing cached for another product: its shared answer is computed (not this visitor's
    # own), and kept for the next visitors of that product.
    other = call(http, seeded, {**SIGNED, "current_item_id": "SKU-ADIDAS-007"})
    assert other.headers["X-Likyly-Cache"] == "DEGRADED" and ids(other)
    assert call(http, seeded, {**ANON, "current_item_id": "SKU-ADIDAS-007"}).headers["X-Likyly-Cache"] == "HIT"
    assert placement_service._computing == 0


def test_a_failing_computation_serves_the_last_good_answer(http, seeded, monkeypatch):
    create_pdp_placement(http, seeded, signals=SIGNALS)
    good = call(http, seeded, ANON)

    def broken(*args, **kwargs):
        raise RuntimeError("database gone")
    monkeypatch.setattr(placement_service, "_rank_and_fill", broken)
    # The shared answer was purged: the stale copy (a day) remains.
    for k in shared_store.client().scan_iter(match=f"likyly:rec:{seeded.client_id}:*"):
        shared_store.client().delete(k)
    served = call(http, seeded, SIGNED)
    assert served.headers["X-Likyly-Cache"] == "DEGRADED"
    assert ids(served) == ids(good)


def test_redis_down_changes_nothing_for_the_store(http, seeded, monkeypatch):
    create_pdp_placement(http, seeded, signals=SIGNALS)

    class Down:
        def __getattr__(self, name):
            def fail(*args, **kwargs):
                raise ConnectionError("Redis is down")
            return fail
    shared_store.use(Down())
    assert call(http, seeded, ANON).headers["X-Likyly-Cache"] == "MISS"
    # Paused after the first failure: the in-process cache takes over.
    assert call(http, seeded, ANON).headers["X-Likyly-Cache"] == "HIT"
    assert call(http, seeded, SIGNED).headers["X-Likyly-Cache"] == "BYPASS"
    assert http.post("/events/view", params=Q, headers=seeded.public, json={"session_id": "sess_a", "item_id": "SKU-NIKE-001"}).status_code == 200


def test_the_session_history_is_read_from_postgres_once(http, seeded, monkeypatch):
    reads = []
    original = db._recent_viewed_work_ids
    monkeypatch.setattr(db, "_recent_viewed_work_ids", lambda *a, **k: reads.append(1) or original(*a, **k))
    for item in ["SKU-NIKE-001", "SKU-ADIDAS-007"]:
        assert http.post("/events/view", params=Q, headers=seeded.public, json={"session_id": "sess_h", "item_id": item}).status_code == 200
    first = db.get_recent_viewed_work_ids_for_session(seeded.client_id, CATALOG, "sess_h", limit=10)
    assert len(first) == 2 and len(reads) == 1
    # A new view joins the list in Redis, most recent last, without a new read.
    assert http.post("/events/view", params=Q, headers=seeded.public, json={"session_id": "sess_h", "item_id": "SKU-NIKE-001"}).status_code == 200
    again = db.get_recent_viewed_work_ids_for_session(seeded.client_id, CATALOG, "sess_h", limit=10)
    assert len(reads) == 1
    assert again == [first[1], first[0]]
    assert db.get_recent_viewed_work_ids_for_session(seeded.client_id, CATALOG, "sess_h", limit=1) == [first[0]]
    # A session with nothing viewed is kept too.
    assert db.get_recent_viewed_work_ids_for_session(seeded.client_id, CATALOG, "sess_none", limit=3) == []
    assert db.get_recent_viewed_work_ids_for_session(seeded.client_id, CATALOG, "sess_none", limit=3) == []
    assert len(reads) == 2
    # Emptying the cache empties the lists: read again.
    rec_cache.purge(seeded.client_id)
    db.get_recent_viewed_work_ids_for_session(seeded.client_id, CATALOG, "sess_h", limit=10)
    assert len(reads) == 3


def test_an_imported_old_view_is_not_the_visit(seeded):
    session_history.recent(seeded.client_id, CATALOG, "sess_old", 5, lambda n: [])
    import ingestion
    from schemas import Event
    old = Event(session_id="sess_old", item_id="SKU-NIKE-001", occurred_at=datetime.now(timezone.utc) - timedelta(days=2))
    ingestion.record_events(seeded.client_id, CATALOG, [("view", old)])
    assert session_history.recent(seeded.client_id, CATALOG, "sess_old", 5, lambda n: pytest.fail("read from Redis")) == []


def test_recommendation_traces_are_written_in_batches(http, seeded, monkeypatch):
    monkeypatch.setattr(rec_log_queue, "ENABLED", True)
    create_pdp_placement(http, seeded, signals=SIGNALS)
    rid = call(http, seeded, ANON).json()["recommendation_id"]
    assert db.get_recommendation(seeded.client_id, rid) is None
    assert rec_log_queue.pending() == 1
    assert rec_log_queue.flush(db.store_recommendations) == 1
    trace = db.get_recommendation(seeded.client_id, rid)
    assert trace["placement"] == PDP_SLUG and trace["item_ids"]
    assert rec_log_queue.pending() == 0


def test_a_trace_postgres_refuses_does_not_block_the_others(seeded, monkeypatch):
    monkeypatch.setattr(rec_log_queue, "ENABLED", True)
    good = dict(recommendation_id="rec_good", client_id=seeded.client_id, product_type=CATALOG, strategy="popular", origin="placement", item_ids=["SKU-NIKE-001"])
    orphan = {**good, "recommendation_id": "rec_orphan", "client_id": 999_999_999}  # no such account
    rec_log_queue.enqueue(orphan, db.store_recommendation)
    rec_log_queue.enqueue(good, db.store_recommendation)
    assert rec_log_queue.flush(db.store_recommendations) == 1
    assert db.get_recommendation(seeded.client_id, "rec_good") is not None
    assert rec_log_queue.pending() == 0
