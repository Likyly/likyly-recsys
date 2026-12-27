"""Views, impressions and clicks written in groups (event_queue.py, write_queue.py): the page
does not wait for the database, nothing is lost or counted twice, and what reads the last
events still sees them."""
import json
import time

import fakeredis
import pytest
from sqlalchemy.exc import OperationalError

import db
import event_queue
import rec_cache
import session_history
import shared_store
import write_queue
from conftest import CATALOG, Q, interactions_of
from test_no_database_per_view import statements


@pytest.fixture(autouse=True)
def redis_store(monkeypatch):
    store = fakeredis.FakeRedis()
    shared_store.use(store)
    rec_cache.clear()
    monkeypatch.setattr(db, "USAGE_FLUSH_SECONDS", 10**9)
    event_queue.queue._written.clear()
    yield store
    shared_store.use(None)
    db._usage_pending.clear()


def send(http, tenant, event_type="view", item="SKU-NIKE-001", session="sess_q", status=200, key="public", **more):
    body = {"item_id": item, "session_id": session, **more}
    response = http.post(f"/events/{event_type}", params=Q, headers=getattr(tenant, key), json=body)
    assert response.status_code == status, response.text
    return response.json()


def write():
    return event_queue.queue.flush(db.insert_interactions)


def test_a_view_does_not_touch_the_database(http, seeded):
    send(http, seeded)
    with statements() as seen:
        for session in ("sess_1", "sess_2"):
            send(http, seeded, session=session)
            send(http, seeded, "click", session=session, recommendation_id="rec_1", placement="home")
    assert seen == []
    assert interactions_of(seeded) == []
    with statements() as seen:
        assert write() == 5
    assert len([s for s in seen if s.startswith("INSERT INTO interactions")]) == 1
    rows = interactions_of(seeded)
    assert [(r.event_type, r.session_id) for r in rows] == [("view", "sess_q"), ("view", "sess_1"), ("click", "sess_1"), ("view", "sess_2"), ("click", "sess_2")]
    assert rows[2].recommendation_id == "rec_1" and rows[2].placement == "home" and rows[2].via == "browser"
    assert event_queue.queue.pending() == 0 and write() == 0


def test_a_known_user_costs_no_query_either(http, seeded):
    send(http, seeded, user_id="user_1", key="secret")
    seen_types = db.get_client_event_type_weights(seeded.client_id)
    assert seen_types["view"] > 0
    with statements() as seen:
        send(http, seeded, user_id="user_1", key="secret", item="SKU-VANS-004")
    assert seen == []


def test_the_time_kept_is_the_visit_not_the_write(http, seeded):
    before = db.utcnow()
    send(http, seeded)
    after = db.utcnow()
    time.sleep(0.05)
    write()
    assert before <= interactions_of(seeded)[0].occurred_at <= after


def test_a_purchase_is_written_at_once_and_knows_the_click_before_it(http, seeded):
    send(http, seeded, "click", recommendation_id="rec_9", placement="pdp")
    send(http, seeded, "purchase", event_id="order-1")
    click, purchase = interactions_of(seeded)
    assert (click.event_type, purchase.event_type) == ("click", "purchase")
    assert purchase.recommendation_id == "rec_9" and purchase.placement == "pdp" and purchase.properties["attribution"] == "click"


def test_an_event_sent_again_is_recorded_once(http, seeded):
    assert send(http, seeded, event_id="v1")["duplicate"] is False
    assert send(http, seeded, event_id="v1")["duplicate"] is True
    write()
    assert send(http, seeded, event_id="v1")["duplicate"] is True
    write()
    assert len(interactions_of(seeded)) == 1
    batch = {"events": [{"event_type": "view", "item_id": "SKU-NIKE-001", "session_id": "s", "event_id": e} for e in ("a", "b", "a")]}
    outcome = http.post("/events/batch", params=Q, headers=seeded.public, json=batch).json()
    assert (outcome["received"], outcome["accepted"], outcome["duplicates"]) == (3, 2, 1)
    write()
    assert len(interactions_of(seeded)) == 3


def test_linking_a_session_takes_the_views_still_waiting(http, seeded):
    send(http, seeded)
    send(http, seeded, item="SKU-VANS-004")
    linked = http.post("/events/identify", params=Q, headers=seeded.secret, json={"session_id": "sess_q", "user_id": "user_7"})
    assert linked.json()["linked_interactions"] == 2
    assert all(r.user_id is not None for r in interactions_of(seeded))


def test_erased_data_does_not_come_back(http, seeded):
    send(http, seeded, user_id="user_gone", key="secret")
    assert http.delete("/users/user_gone", params=Q, headers=seeded.secret).status_code == 200
    write()
    assert interactions_of(seeded) == []
    send(http, seeded, user_id="user_gone", key="secret")  # the same person again: a new id
    write()
    with db.SessionLocal() as session:
        known = {i for i, in session.query(db.IdMapModel.internal_id).filter_by(client_id=seeded.client_id, kind="user")}
    assert {r.user_id for r in interactions_of(seeded)} == known
    send(http, seeded)
    db.erase_catalog_data(seeded.client_id, CATALOG)
    write()
    assert interactions_of(seeded) == []


def test_the_integration_checks_see_the_last_events(http, seeded):
    send(http, seeded, "impression", placement="home")
    since = db.utcnow() - db.timedelta(minutes=5)
    assert db.count_recent_interactions_by_type(seeded.client_id, "impression", since) == 1
    assert len(db.list_recent_interactions(seeded.client_id, ["impression"], since)) == 1


def test_the_last_views_feed_recommendations_before_they_are_written(http, seeded):
    seen = lambda: db.get_recent_viewed_work_ids_for_session(seeded.client_id, CATALOG, "sess_q")
    ids = db.resolve_internal_ids(seeded.client_id, CATALOG, "item", ["SKU-NIKE-001", "SKU-VANS-004"])
    nike, vans = ids["SKU-NIKE-001"], ids["SKU-VANS-004"]
    assert seen() == []
    send(http, seeded)
    assert seen() == [nike]
    send(http, seeded, item="SKU-VANS-004")
    send(http, seeded, user_id="user_3", key="secret")
    assert seen() == [vans, nike]
    write()
    assert seen() == [vans, nike]
    user = db.resolve_internal_ids(seeded.client_id, CATALOG, "user", ["user_3"])["user_3"]
    send(http, seeded, item="SKU-VANS-004", user_id="user_3", key="secret")
    assert db.get_recent_viewed_work_ids(seeded.client_id, CATALOG, user) == [nike, vans]
    assert session_history.MAX_ITEMS >= 10


def test_a_database_that_stops_answering_loses_nothing(http, seeded):
    send(http, seeded)
    send(http, seeded, "click")

    def down(rows):
        raise OperationalError("insert", {}, Exception("server closed the connection"))
    with pytest.raises(OperationalError):
        event_queue.queue.flush(down)
    assert event_queue.queue.pending() == 2
    assert write() == 2
    assert len(interactions_of(seeded)) == 2


def test_a_row_the_database_refuses_does_not_block_the_others(http, seeded):
    send(http, seeded)
    row = json.loads(shared_store.client().lindex(event_queue.queue.key, 0))
    shared_store.client().rpush(event_queue.queue.key, json.dumps({**row, "client_id": 999_999_999, "_q": "orphan"}))
    send(http, seeded, "click")
    assert write() == 2
    assert event_queue.queue.pending() == 0 and len(interactions_of(seeded)) == 2


def test_a_write_redis_did_not_hear_about_is_not_done_twice(http, seeded, monkeypatch):
    send(http, seeded)
    real = shared_store.run
    calls = []

    def losing_the_trim(fn, default):
        calls.append(fn)
        return default if "ltrim" in fn.__code__.co_names else real(fn, default)
    monkeypatch.setattr(write_queue.shared_store, "run", losing_the_trim)
    assert write() == 1
    monkeypatch.setattr(write_queue.shared_store, "run", real)
    assert event_queue.queue.pending() == 1
    send(http, seeded, "click")
    assert write() == 1
    assert event_queue.queue.pending() == 0 and len(interactions_of(seeded)) == 2


def test_one_process_writes_at_a_time(http, seeded, redis_store):
    send(http, seeded)
    redis_store.set(event_queue.queue._lock_key, "another-process", ex=60)
    assert write() == 0 and event_queue.queue.pending() == 1
    redis_store.delete(event_queue.queue._lock_key)
    assert write() == 1


def test_without_redis_events_are_written_at_once(http, seeded):
    shared_store.use(None)
    assert send(http, seeded, event_id="d1")["duplicate"] is False
    assert send(http, seeded, event_id="d1")["duplicate"] is True
    assert len(interactions_of(seeded)) == 1


def test_an_unknown_catalog_is_still_refused(http, seeded):
    send(http, seeded)
    response = http.post("/events/view", params={"data_product_type": "typo"}, headers=seeded.public, json={"item_id": "x", "session_id": "s"})
    assert response.status_code == 422


def test_retraining_is_checked_once_a_minute_for_views(http, seeded, api, monkeypatch):
    checks = []
    monkeypatch.setattr(api, "maybe_trigger_auto_retrain", lambda *a: checks.append(a[:2]))
    api._retrain_checked_at.clear()
    send(http, seeded)
    assert checks == []  # the model learns from identified users only
    for _ in range(3):
        send(http, seeded, user_id="user_1", key="secret")
    assert checks == [(seeded.client_id, CATALOG)]
    send(http, seeded, "purchase", user_id="user_1", key="secret")
    assert len(checks) == 2
