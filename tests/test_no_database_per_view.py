"""A page view must not read PostgreSQL when nothing changed (hot_cache.py, rec_cache.py): the
database is remote and its outgoing traffic is metered - reading the catalog again every minute
used up Supabase's quota in December 2026. These tests count the SQL statements of a call."""
import contextlib
import time

import fakeredis
import numpy as np
import pytest
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity
from sqlalchemy import event

import app as app_module
import db
import hot_cache
import modelData
import rec_cache
import rec_log_queue
import shared_store
from conftest import CATALOG, Q
from test_placements import PDP_SLUG, create_pdp_placement

SIGNALS = {"required": ["current_item_id"], "optional": ["session_id", "user_id"]}


@pytest.fixture(autouse=True)
def redis_store(monkeypatch):
    store = fakeredis.FakeRedis()
    shared_store.use(store)
    rec_cache.clear()
    monkeypatch.setattr(db, "USAGE_FLUSH_SECONDS", 10**9)
    monkeypatch.setattr(rec_log_queue, "ENABLED", True)
    # Read once a minute whatever happens: not in the middle of a count.
    monkeypatch.setattr(app_module, "_read_only_users", (time.monotonic(), frozenset()))
    yield store
    shared_store.use(None)
    db._usage_pending.clear()


@pytest.fixture
def shop(http, seeded):
    db.set_client_plan(seeded.client_id, db.PLAN_FREE)
    create_pdp_placement(http, seeded, signals=SIGNALS)
    return seeded


@contextlib.contextmanager
def statements():
    seen = []

    def note(conn, cursor, statement, *_):
        seen.append(statement)
    event.listen(db.engine, "before_cursor_execute", note)
    try:
        yield seen
    finally:
        event.remove(db.engine, "before_cursor_execute", note)


def view(http, tenant, item="SKU-NIKE-001", session="sess_a"):
    response = http.post(f"/placements/{PDP_SLUG}/recommend", headers=tenant.public, json={"context": {"current_item_id": item, "session_id": session}})
    assert response.status_code == 200, response.text
    return response


def test_an_answer_already_known_runs_no_sql(http, shop):
    first = view(http, shop)
    with statements() as seen:
        again = view(http, shop, session="sess_b")
    assert again.headers["X-Likyly-Cache"] == "HIT"
    assert again.json()["items"] == first.json()["items"]
    assert seen == []


def test_another_product_is_computed_without_reading_the_catalog(http, shop):
    view(http, shop)
    with statements() as seen:
        assert view(http, shop, item="SKU-VANS-004").headers["X-Likyly-Cache"] == "MISS"
    # Only its nearest neighbours by vector: a few ids and distances.
    assert len(seen) == 1 and "<=>" in seen[0]


def test_no_read_of_a_call_brings_vectors_back(http, shop):
    with statements() as seen:
        view(http, shop)
    for statement in seen:
        assert "embedding" not in statement.split("FROM")[0].replace("products.embedding <=> products_1.embedding AS distance", ""), statement


def test_a_changed_product_is_seen_on_the_next_view(http, shop):
    view(http, shop)
    shown = view(http, shop).json()["items"][0]["item_id"]
    assert http.put(f"/items/{shown}", params=Q, headers=shop.secret, json={"title": "Renamed shoe", "properties": {"price": 12.5}}).status_code == 200
    after = view(http, shop)
    assert after.headers["X-Likyly-Cache"] == "MISS"
    for item in after.json()["items"]:
        if item["item_id"] == shown:
            assert item["title"] == "Renamed shoe" and item["properties"]["price"] == 12.5
    assert http.post("/items/delete", params=Q, headers=shop.secret, json={"item_ids": [shown]}).status_code == 200
    assert shown not in [i["item_id"] for i in view(http, shop).json()["items"]]


def test_a_write_by_another_process_is_seen(shop, redis_store):
    assert len(db.fetch_products(CATALOG, client_id=shop.client_id)) == 8
    with db.SessionLocal() as session:
        session.query(db.ProductModel).filter_by(client_id=shop.client_id, product_type=CATALOG).filter(db.ProductModel.title.like("Vans%")).delete(synchronize_session=False)
        session.commit()
    assert len(db.fetch_products(CATALOG, client_id=shop.client_id)) == 8  # nothing told this process
    redis_store.set(db._catalog_version_key(shop.client_id, CATALOG), "written-elsewhere")
    assert len(db.fetch_products(CATALOG, client_id=shop.client_id)) == 7


def test_a_stopped_key_or_workspace_is_refused_on_the_next_call(http, shop):
    call = lambda: http.post(f"/placements/{PDP_SLUG}/recommend", headers=shop.public, json={"context": {"current_item_id": "SKU-NIKE-001"}}).status_code  # noqa: E731
    assert call() == 200
    db.set_client_active(shop.client_id, False)
    assert call() == 401
    db.set_client_active(shop.client_id, True)
    assert call() == 200
    db.revoke_public_key(shop.client_id)
    assert call() == 401


def test_a_placement_switched_off_stops_at_once(http, shop):
    view(http, shop)
    db.update_placement(shop.client_id, PDP_SLUG, enabled=False)
    assert http.post(f"/placements/{PDP_SLUG}/recommend", headers=shop.public, json={"context": {"current_item_id": "SKU-NIKE-001"}}).status_code == 404


def test_a_value_read_while_it_was_being_changed_is_not_kept():
    def load():
        hot_cache.drop("thing", 1)  # the write lands during the read
        return "old"
    assert hot_cache.get_or_load(("thing", 1), load) == "old"
    assert hot_cache.get_or_load(("thing", 1), lambda: "new") == "new"


def test_the_cache_stays_bounded(monkeypatch):
    monkeypatch.setattr(hot_cache, "MAX_ENTRIES", 10)
    for i in range(50):
        hot_cache.get_or_load(("many", i), lambda i=i: i)
    assert len(hot_cache._entries) <= 10


def test_usage_is_counted_in_groups(shop):
    db.flush_client_usage()
    with statements() as seen:
        for _ in range(5):
            db.touch_client_usage(shop.client_id)
    assert seen == []
    def counted():
        with db.SessionLocal() as session:
            return sum(r.request_count for r in session.query(db.ApiUsageDailyModel).filter_by(client_id=shop.client_id))
    before = counted()
    db.flush_client_usage()
    assert counted() == before + 5


def test_text_similarity_is_the_same_as_the_whole_matrix():
    texts = ["red running shoe", "blue running shoe", "winter boot leather", "leather shoe red", "canvas"]
    whole = cosine_similarity(TfidfVectorizer(stop_words=["the"]).fit_transform(texts))
    rows = modelData.text_similarity(texts, ["the"])
    assert rows.shape == whole.shape
    for i in range(len(texts)):
        assert np.allclose(rows[i], whole[i], atol=1e-12) and rows[i, 0] == pytest.approx(whole[i, 0])
