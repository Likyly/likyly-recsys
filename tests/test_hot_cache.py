"""hot_cache.py: the reads every recommendation call makes are kept a minute, and the writes
that change them are seen at once."""
import db
import hot_cache
from conftest import make_tenant

CATALOG = "hot"


def test_a_written_product_is_seen_at_once(tenant):
    db.upsert_product_profile(CATALOG, 1, "First", client_id=tenant.client_id)
    assert db.fetch_products(CATALOG, client_id=tenant.client_id)["title"].tolist() == ["First"]
    db.upsert_product_profile(CATALOG, 2, "Second", client_id=tenant.client_id)
    assert sorted(db.fetch_products(CATALOG, client_id=tenant.client_id)["title"]) == ["First", "Second"]
    db.delete_product_profile(CATALOG, 1, client_id=tenant.client_id)
    assert db.fetch_products(CATALOG, client_id=tenant.client_id)["title"].tolist() == ["Second"]
    db.delete_catalog(tenant.client_id, CATALOG)
    assert db.fetch_products(CATALOG, client_id=tenant.client_id).empty


def test_changing_what_was_returned_does_not_change_the_cache(tenant):
    db.upsert_product_profile(CATALOG, 1, "First", client_id=tenant.client_id)
    got = db.fetch_products(CATALOG, client_id=tenant.client_id)
    got.loc[:, "title"] = "Changed"
    types = db.get_client_event_types(tenant.client_id)
    types[0]["weight"] = 99
    assert db.fetch_products(CATALOG, client_id=tenant.client_id)["title"].tolist() == ["First"]
    assert db.get_client_event_types(tenant.client_id)[0]["weight"] != 99


def test_a_plan_change_applies_at_once():
    tenant = make_tenant(db.PLAN_FREE)
    assert db.get_client_plan(tenant.client_id) == db.PLAN_FREE
    db.set_client_plan(tenant.client_id, db.PLAN_PRO)
    assert db.get_client_plan(tenant.client_id) == db.PLAN_PRO


def test_an_event_type_change_applies_at_once(tenant):
    assert "reservation" not in db.get_client_event_type_weights(tenant.client_id)
    db.upsert_client_event_type(tenant.client_id, "reservation", "Réservation", "fort")
    assert db.get_client_event_type_weights(tenant.client_id)["reservation"] > 0
    db.delete_client_event_type(tenant.client_id, "reservation")
    assert "reservation" not in db.get_client_event_type_weights(tenant.client_id)


def test_an_entry_expires_and_one_account_is_dropped_alone():
    loads = []
    def load(name):
        return lambda: loads.append(name) or name
    assert hot_cache.get_or_load(("x", 1), load("a"), ttl=0) == "a"
    assert hot_cache.get_or_load(("x", 1), load("b")) == "b"  # the first one had expired
    assert hot_cache.get_or_load(("x", 1), load("c")) == "b"
    hot_cache.get_or_load(("x", 2), load("d"))
    hot_cache.drop_client(1)
    assert hot_cache.get_or_load(("x", 1), load("e")) == "e"
    assert hot_cache.get_or_load(("x", 2), load("f")) == "d"
    assert loads == ["a", "b", "d", "e"]
