"""The copy of a catalog brought up to date by reading only what changed (catalog_copy.py)."""
import contextlib
import json

import fakeredis
import pandas as pd
import pytest
from sqlalchemy import event, text

import catalog_copy
import db
import hot_cache
import rec_cache
import shared_store
from conftest import CATALOG, Q


@pytest.fixture(autouse=True)
def redis_store():
    store = fakeredis.FakeRedis()
    shared_store.use(store)
    rec_cache.clear()
    catalog_copy.clear()
    yield store
    shared_store.use(None)
    catalog_copy.clear()


@contextlib.contextmanager
def reads():
    """(statement, rows it returned) of every SELECT on the products."""
    seen = []

    def note(conn, cursor, statement, *_):
        if "FROM products" in statement:
            seen.append((statement, cursor.rowcount))
    event.listen(db.engine, "after_cursor_execute", note)
    try:
        yield seen
    finally:
        event.remove(db.engine, "after_cursor_execute", note)


def put(http, tenant, item_id, title, **properties):
    assert http.put(f"/items/{item_id}", params=Q, headers=tenant.secret, json={"title": title, "properties": properties}).status_code in (200, 201)


def elsewhere(tenant, statement, **params):
    """A write no process was told about but the catalog's version (another process made it)."""
    with db.SessionLocal() as session:
        session.execute(text(statement), {"c": tenant.client_id, "p": CATALOG, **params})
        session.commit()
    shared_store.client().set(db._catalog_version_key(tenant.client_id, CATALOG), "another-process")


def assert_exact(tenant):
    """The copy, and all that is made from it, is what the database has."""
    pd.testing.assert_frame_equal(
        db.fetch_products(CATALOG, client_id=tenant.client_id),
        db._fetch_products(CATALOG, None, None, tenant.client_id, None, None, db.DEFAULT_ITEM_SORT),
    )
    with db.SessionLocal() as session:
        stored = {w: p for w, p in session.query(db.ProductModel.work_id, db.ProductModel.properties).filter_by(client_id=tenant.client_id, product_type=CATALOG)}
        ids = {i: e for i, e in session.query(db.IdMapModel.internal_id, db.IdMapModel.external_id).filter_by(client_id=tenant.client_id, product_type=CATALOG, kind="item")}
    assert db.fetch_item_properties(tenant.client_id, CATALOG, list(stored)) == stored
    assert db.resolve_external_ids(tenant.client_id, CATALOG, "item", list(stored)) == {w: ids[w] for w in stored}
    assert db.fetch_catalog_attributes(tenant.client_id, CATALOG) == (sorted(stored), [stored[w] or {} for w in sorted(stored)])


def test_a_changed_product_costs_that_product(http, seeded):
    assert_exact(seeded)
    with reads() as seen:
        put(http, seeded, "SKU-VANS-004", "Vans Old Skool", price=59.0)
        db.fetch_products(CATALOG, client_id=seeded.client_id)
    assert [n for s, n in seen if "p.title" in s] == [1]
    assert not any("work_id, " in s and n > 1 for s, n in seen)
    assert_exact(seeded)


def test_nothing_changed_costs_one_line(http, seeded):
    db.fetch_products(CATALOG, client_id=seeded.client_id)
    hot_cache.clear()  # an hour later
    with reads() as seen:
        db.fetch_products(CATALOG, client_id=seeded.client_id)
        db.fetch_item_properties(seeded.client_id, CATALOG, [0])
    assert [n for _, n in seen] == [1]


def test_added_and_deleted_products_are_seen(http, seeded):
    assert_exact(seeded)
    put(http, seeded, "SKU-NEW", "New shoe", price=10)
    assert_exact(seeded)
    assert http.post("/items/delete", params=Q, headers=seeded.secret, json={"item_ids": ["SKU-NIKE-001", "SKU-VANS-004"]}).status_code == 200
    with reads() as seen:
        assert len(db.fetch_products(CATALOG, client_id=seeded.client_id)) == 7
    assert not any("p.title" in s and n > 0 for s, n in seen)  # only write times were read
    assert_exact(seeded)
    # One leaves, another arrives: the same number of products.
    assert http.post("/items/delete", params=Q, headers=seeded.secret, json={"item_ids": ["SKU-NEW"]}).status_code == 200
    put(http, seeded, "SKU-OTHER", "Other shoe")
    assert_exact(seeded)


def test_a_write_dated_before_the_copy_is_seen(http, seeded):
    """Two writes that cross: the one committed last can carry the older time."""
    assert_exact(seeded)
    elsewhere(seeded, "UPDATE products SET title = 'Late', updated_at = updated_at - INTERVAL '1 day' WHERE client_id = :c AND product_type = :p AND title LIKE 'Vans%'")
    assert "Late" in set(db.fetch_products(CATALOG, client_id=seeded.client_id)["title"])
    assert_exact(seeded)


def test_an_emptied_catalog_starts_again(http, seeded):
    assert_exact(seeded)
    db.delete_catalog(seeded.client_id, CATALOG)
    assert db.fetch_products(CATALOG, client_id=seeded.client_id).empty
    put(http, seeded, "SKU-FIRST", "First again")  # its internal id is one a deleted product had
    assert_exact(seeded)
    assert db.resolve_external_ids(seeded.client_id, CATALOG, "item", [0]) == {0: "SKU-FIRST"}


def test_a_new_process_starts_from_the_copy_in_redis(http, seeded, redis_store, monkeypatch):
    monkeypatch.setattr(catalog_copy, "REDIS_SAVE_EVERY_SECONDS", 0)
    put(http, seeded, "SKU-LAST", "The last write")
    assert_exact(seeded)
    elsewhere(seeded, "UPDATE products SET title = 'Changed while it was stopped', updated_at = now() WHERE client_id = :c AND product_type = :p AND title LIKE 'Vans%'")
    catalog_copy.clear()
    hot_cache.clear()
    with reads() as seen:
        assert len(db.fetch_products(CATALOG, client_id=seeded.client_id)) == 9
    assert [n for _, n in seen] == [1, 1]
    assert_exact(seeded)
    # An unreadable copy is read from the database.
    redis_store.set(catalog_copy._redis_key(seeded.client_id, CATALOG), b"not a copy")
    catalog_copy.clear()
    hot_cache.clear()
    assert_exact(seeded)


def test_every_day_the_whole_catalog_is_read(seeded, monkeypatch):
    db.fetch_products(CATALOG, client_id=seeded.client_id)
    with db.SessionLocal() as session:  # by hand, without its time nor its version
        session.execute(text("UPDATE products SET price = 7 WHERE client_id = :c"), {"c": seeded.client_id})
        session.commit()
    hot_cache.clear()
    assert set(db.fetch_products(CATALOG, client_id=seeded.client_id)["price"]) == {100.0}
    monkeypatch.setattr(catalog_copy, "FULL_READ_SECONDS", -1)
    hot_cache.clear()
    assert set(db.fetch_products(CATALOG, client_id=seeded.client_id)["price"]) == {7.0}


def test_without_redis_the_copy_still_works(http, seeded):
    shared_store.use(None)
    hot_cache.clear()
    assert_exact(seeded)
    put(http, seeded, "SKU-VANS-004", "Vans", price=2)
    assert_exact(seeded)


def test_copies_are_bounded_and_forgotten_with_the_account(seeded, monkeypatch, redis_store):
    monkeypatch.setattr(catalog_copy, "MAX_ROWS", 10)
    for n in range(3):
        catalog_copy._keep((seeded.client_id, f"c{n}"), catalog_copy.CatalogCopy({i: (0,) for i in range(6)}, 0))
    assert list(catalog_copy._copies) == [(seeded.client_id, "c2")]
    db.fetch_products(CATALOG, client_id=seeded.client_id)
    assert redis_store.keys("likyly:cat:*")
    db.delete_client(seeded.client_id)
    assert not catalog_copy._copies and not redis_store.keys("likyly:cat:*")


def test_a_write_does_not_download_the_vector(http, seeded):
    statements = []
    def note(conn, cursor, statement, *_):
        statements.append(statement)
    event.listen(db.engine, "before_cursor_execute", note)
    try:
        put(http, seeded, "SKU-VANS-004", "Vans", price=3)
        http.post("/items/import", params=Q, headers=seeded.secret, json={"items": [{"item_id": "SKU-VANS-004", "title": "Vans"}]})
    finally:
        event.remove(db.engine, "before_cursor_execute", note)
    assert not [s for s in statements if s.lstrip().startswith("SELECT") and "products.embedding AS" in s], statements


def test_values_keep_their_type_through_redis():
    row = (1, "é-1", "t", None, None, None, 1999, None, 0.1 + 0.2, {"a": [1, 2.5, None, True], "n": 10**15})
    assert tuple(json.loads(json.dumps(row))) == row
