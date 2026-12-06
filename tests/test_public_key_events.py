"""What the public key may write: everything a site sends, but no new event type or catalog, small
batches, a purchase ceiling - and every event says where it came from ("browser" / "server"), a
browser purchase becoming "server" (confirmed) when the store's server sends it again."""
from sqlalchemy import text

import db
import ingestion


def _via(client_id: int) -> list[tuple[str, str]]:
    with db.SessionLocal() as session:
        return [tuple(r) for r in session.execute(text(
            "SELECT event_id, via FROM interactions WHERE client_id = :c ORDER BY id"), {"c": client_id})]


def _purchase(event_id: str, session_id: str = "s1", item: str = "SKU-1") -> dict:
    return {"session_id": session_id, "item_id": item, "event_id": event_id, "properties": {"price": 10, "order_id": event_id}}


def test_each_event_says_which_key_sent_it(http, tenant):
    assert http.post("/events/view", headers=tenant.public, json={"session_id": "s", "item_id": "a", "event_id": "b1"}).status_code == 200
    assert http.post("/events/view", headers=tenant.secret, json={"session_id": "s", "item_id": "a", "event_id": "s1"}).status_code == 200
    assert _via(tenant.client_id) == [("b1", "browser"), ("s1", "server")]


def test_the_server_confirms_a_purchase_the_browser_sent(http, tenant):
    """The Shopify pixel's purchase, then the app's order webhook with the same event_id."""
    assert http.post("/events/purchase", headers=tenant.public, json=_purchase("order-1")).status_code == 200
    assert _via(tenant.client_id) == [("order-1", "browser")]
    replay = http.post("/events/purchase", headers=tenant.secret, json=_purchase("order-1"))
    assert replay.json()["duplicate"] is True  # still one purchase...
    assert _via(tenant.client_id) == [("order-1", "server")]  # ...now confirmed


def test_a_server_event_never_goes_back_to_browser(http, tenant):
    assert http.post("/events/purchase", headers=tenant.secret, json=_purchase("order-2")).status_code == 200
    assert http.post("/events/purchase", headers=tenant.public, json=_purchase("order-2")).status_code == 200
    assert _via(tenant.client_id) == [("order-2", "server")]


def test_the_public_key_sends_only_known_event_types(http, tenant):
    refused = http.post("/events/made_up_type", headers=tenant.public, json={"session_id": "s", "item_id": "a"})
    assert refused.status_code == 422 and "made_up_type" in refused.json()["detail"]
    # The secret key still registers a new type on first use - and the public key may send it then.
    assert http.post("/events/reservation", headers=tenant.secret, json={"session_id": "s", "item_id": "a"}).status_code == 200
    assert http.post("/events/reservation", headers=tenant.public, json={"session_id": "s", "item_id": "a"}).status_code == 200
    # Aliases of official types are fine.
    assert http.post("/events/product_view", headers=tenant.public, json={"session_id": "s", "item_id": "a"}).status_code == 200


def test_the_public_key_writes_only_into_existing_catalogs(http, tenant):
    # A brand-new workspace: its first catalog may come from the browser.
    assert http.post("/events/view?data_product_type=shop", headers=tenant.public, json={"session_id": "s", "item_id": "a"}).status_code == 200
    refused = http.post("/events/view?data_product_type=other", headers=tenant.public, json={"session_id": "s", "item_id": "a"})
    assert refused.status_code == 422 and "other" in refused.json()["detail"]
    assert http.post("/events/view?data_product_type=other", headers=tenant.secret, json={"session_id": "s", "item_id": "a"}).status_code == 200


def test_a_catalog_the_owner_set_up_takes_browser_events_before_its_first_sync(http, tenant):
    """A source just connected (not synced yet) names a catalog: it's the owner's."""
    assert http.post("/events/view?data_product_type=shop", headers=tenant.public, json={"session_id": "s", "item_id": "a"}).status_code == 200
    assert http.post("/events/view?data_product_type=shoes", headers=tenant.public, json={"session_id": "s", "item_id": "a"}).status_code == 422
    source = http.post("/data-sources", headers=tenant.secret, json={
        "name": "Shoes", "type": "csv_url", "product_type": "shoes", "config": {"url": "https://example.com/shoes.csv"}})
    assert source.status_code in (200, 201), source.text
    assert http.post("/events/view?data_product_type=shoes", headers=tenant.public, json={"session_id": "s", "item_id": "a"}).status_code == 200



def test_public_key_batches_are_small(http, tenant):
    events = [{"event_type": "view", "session_id": "s", "item_id": f"i{n}"} for n in range(ingestion.BROWSER_BATCH_LIMIT + 1)]
    assert http.post("/events/batch", headers=tenant.public, json={"events": events}).status_code == 422
    assert http.post("/events/batch", headers=tenant.public, json={"events": events[:-1]}).status_code == 200
    assert http.post("/events/batch", headers=tenant.secret, json={"events": events}).status_code == 200


def test_a_browser_can_declare_only_so_many_purchases_an_hour(http, tenant, monkeypatch):
    monkeypatch.setattr(ingestion, "BROWSER_PURCHASES_PER_VISITOR_HOUR", 3)
    for n in range(3):
        assert http.post("/events/purchase", headers=tenant.public, json=_purchase(f"o{n}")).status_code == 200
    refused = http.post("/events/purchase", headers=tenant.public, json=_purchase("o3"))
    assert refused.status_code == 429 and refused.headers["retry-after"] == "3600"
    # Another visitor still can; the store's server is never limited.
    assert http.post("/events/purchase", headers={**tenant.public, "X-Forwarded-For": "203.0.113.9"}, json=_purchase("o4")).status_code == 200
    assert http.post("/events/purchase", headers=tenant.secret, json=_purchase("o5")).status_code == 200
    # Views are not purchases: never counted.
    assert http.post("/events/view", headers=tenant.public, json={"session_id": "s", "item_id": "a"}).status_code == 200


def test_a_workspace_receives_only_so_many_browser_purchases_an_hour(http, tenant, other_tenant, monkeypatch):
    monkeypatch.setattr(ingestion, "BROWSER_PURCHASES_PER_WORKSPACE_HOUR", 2)
    for n in range(2):
        assert http.post("/events/purchase", headers={**tenant.public, "X-Forwarded-For": f"203.0.113.{n}"}, json=_purchase(f"w{n}")).status_code == 200
    assert http.post("/events/purchase", headers={**tenant.public, "X-Forwarded-For": "203.0.113.50"}, json=_purchase("w2")).status_code == 429
    # Another workspace has its own ceiling.
    assert http.post("/events/purchase", headers=other_tenant.public, json=_purchase("w3")).status_code == 200


def test_the_figures_say_how_many_purchases_the_server_confirmed(http, tenant):
    from datetime import datetime, timedelta, timezone
    since = datetime.now(timezone.utc) - timedelta(days=1)
    rec = {"recommendation_id": "rec_x"}
    http.post("/events/purchase", headers=tenant.public, json={**_purchase("a1"), **rec})  # browser only
    http.post("/events/purchase", headers=tenant.public, json={**_purchase("a2"), **rec})  # browser, then...
    http.post("/events/purchase", headers=tenant.secret, json={**_purchase("a2"), **rec})  # ...confirmed
    http.post("/events/purchase", headers=tenant.secret, json={**_purchase("a3"), **rec})  # server

    revenue = db.recommendation_attributed_revenue(tenant.client_id, since)
    assert (revenue["purchases"], revenue["revenue"]) == (3, 30.0)  # nothing dropped
    assert (revenue["confirmed_purchases"], revenue["confirmed_revenue"]) == (2, 20.0)
    by_day = db.recommendation_attributed_revenue_by_day(tenant.client_id, since, datetime.now(timezone.utc))
    day = next(iter(by_day.values()))
    assert (day["purchases"], day["confirmed_purchases"], day["confirmed_revenue"]) == (3, 2, 20.0)
    tracking = db.purchase_tracking_status(tenant.client_id, since)
    assert (tracking["purchases"], tracking["purchases_confirmed"], tracking["purchases_browser_only"]) == (3, 2, 1)
    assert db.count_orders_since(tenant.client_id, since) == 3
    assert db.count_confirmed_orders_since(tenant.client_id, since) == 2
