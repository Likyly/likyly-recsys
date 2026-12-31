"""GET /analytics/* - the key-authenticated performance numbers (secret key, or a developer key
with `analytics:read`), e.g. for the WordPress plugin. Same plan rules as the console's
/clients/me/analytics/*: window clamped to the plan, per-placement breakdown on every plan,
detail and top items Pro only."""
import uuid
from datetime import date, timedelta

import pytest

import db
from conftest import Q, make_tenant

ENDPOINTS = ["/analytics/summary", "/analytics/placements", "/analytics/detail", "/analytics/items", "/analytics/plan"]


def _money(revenue: dict) -> dict:
    """purchases and revenue (the confirmed share is tested in test_public_key_events.py)."""
    return {k: revenue[k] for k in ("purchases", "revenue")}



def _placement(http, tenant, slug):
    response = http.post("/placements", headers=tenant.secret, json={
        "slug": slug, "name": slug, "context_type": "product_page", "product_type": "shop",
        "limit": 4, "strategy": "auto", "signals": {"required": [], "optional": ["session_id"]},
    })
    assert response.status_code == 201, response.text


def _recommend(http, tenant, slug):
    response = http.post(f"/placements/{slug}/recommend", headers=tenant.public, json={"context": {"session_id": "sess_1"}})
    assert response.status_code == 200, response.text
    body = response.json()
    return body["recommendation_id"], [item["item_id"] for item in body["items"]]


def _event(http, tenant, event_type, item_id, recommendation_id=None, placement=None, price=None, quantity=None, currency=None):
    payload = {"item_id": item_id, "session_id": "sess_1"}
    if recommendation_id:
        payload["recommendation_id"] = recommendation_id
    if placement:
        payload["placement"] = placement
    if event_type == "purchase":
        payload["event_id"] = f"purchase_{uuid.uuid4().hex[:8]}"
    if price is not None:
        payload["properties"] = {"price": price, **({"currency": currency} if currency else {})}
    if quantity is not None:
        payload["quantity"] = quantity
    response = http.post(f"/events/{event_type}", headers=tenant.public, params=Q, json=payload)
    assert response.status_code == 200, response.text


@pytest.fixture
def pro(http, seeded):
    db.set_client_plan(seeded.client_id, db.PLAN_PRO)
    return seeded


# --- auth -----------------------------------------------------------------------------------

@pytest.mark.parametrize("path", ENDPOINTS)
def test_secret_key_reads_every_endpoint(http, pro, path):
    assert http.get(path, headers=pro.secret).status_code == 200


@pytest.mark.parametrize("path", ENDPOINTS)
def test_public_key_is_refused(http, pro, path):
    response = http.get(path, headers=pro.public)
    assert response.status_code == 403
    assert "analytics:read" in response.json()["detail"]


@pytest.mark.parametrize("path", ENDPOINTS)
def test_missing_or_unknown_key_is_401(http, path):
    assert http.get(path).status_code == 401
    assert http.get(path, headers={"X-API-Key": "lk_not_a_real_key"}).status_code == 401


@pytest.mark.parametrize("path", ENDPOINTS)
def test_developer_key_needs_the_analytics_read_scope(http, pro, path):
    _, granted = db.create_developer_key(pro.client_id, "plugin", ["analytics:read"])
    _, other = db.create_developer_key(pro.client_id, "agent", ["placements:read", "sources:read"])
    assert http.get(path, headers={"X-API-Key": granted}).status_code == 200
    assert http.get(path, headers={"X-API-Key": other}).status_code == 403


def test_analytics_read_is_a_mintable_scope(http, monkeypatch):
    import app as app_module
    uid = f"sb-analytics-{uuid.uuid4().hex[:6]}"
    monkeypatch.setattr(app_module, "_decode_supabase_jwt", lambda authorization: {"sub": uid, "email": "a@example.com"})
    auth = {"Authorization": "Bearer fake"}
    http.post("/clients/me", headers=auth)
    created = http.post("/clients/me/developer-keys", headers=auth, json={"name": "wp", "scopes": ["analytics:read"]})
    assert created.status_code in (200, 201), created.text
    assert http.get("/analytics/summary", headers={"X-API-Key": created.json()["key"]}).status_code == 200


# --- window and plan gating -----------------------------------------------------------------

def test_free_window_is_clamped_to_thirty_days_and_says_so(http, seeded):
    db.set_client_plan(seeded.client_id, db.PLAN_FREE)
    today = date.today()
    body = http.get("/analytics/summary", headers=seeded.secret, params={"start": (today - timedelta(days=60)).isoformat(), "end": today.isoformat()}).json()
    assert body["end"] == today.isoformat()
    assert body["start"] == (today - timedelta(days=29)).isoformat()
    assert (body["plan"], body["window_days"], body["max_window_days"]) == ("free", 30, 30)


def test_pro_window_goes_up_to_ninety_days(http, pro):
    today = date.today()
    body = http.get("/analytics/placements", headers=pro.secret, params={"start": (today - timedelta(days=200)).isoformat(), "end": today.isoformat()}).json()
    assert body["start"] == (today - timedelta(days=89)).isoformat()
    assert (body["plan"], body["window_days"], body["max_window_days"]) == ("pro", 90, 90)


def test_summary_defaults_to_seven_days(http, pro):
    body = http.get("/analytics/summary", headers=pro.secret).json()
    assert body["window_days"] == 7 and body["end"] == date.today().isoformat()


def test_bad_date_is_422(http, pro):
    assert http.get("/analytics/summary", headers=pro.secret, params={"start": "yesterday"}).status_code == 422
    assert http.get("/analytics/items", headers=pro.secret, params={"limit": 51}).status_code == 422
    assert http.get("/analytics/items", headers=pro.secret, params={"limit": 0}).status_code == 422


@pytest.mark.parametrize("path", ["/analytics/detail", "/analytics/items"])
def test_the_revenue_dashboard_is_free(http, seeded, path):
    """The daily trend with revenue and the best products: what other recommendation apps
    charge for, free here (Pro keeps the longer history)."""
    db.set_client_plan(seeded.client_id, db.PLAN_FREE)
    response = http.get(path, headers=seeded.secret)
    assert response.status_code == 200, response.text
    assert response.json()["max_window_days"] == 30


def test_placements_summary_and_plan_are_available_on_free(http, seeded):
    db.set_client_plan(seeded.client_id, db.PLAN_FREE)
    _placement(http, seeded, "pdp")
    recommendation_id, items = _recommend(http, seeded, "pdp")
    _event(http, seeded, "impression", items[0], recommendation_id, "pdp")
    _event(http, seeded, "click", items[0], recommendation_id, "pdp")

    summary = http.get("/analytics/summary", headers=seeded.secret).json()
    assert (summary["recommendations_served"], summary["impressions"], summary["clicks"], summary["ctr"]) == (1, 1, 1, 1.0)

    placements = http.get("/analytics/placements", headers=seeded.secret)
    assert placements.status_code == 200
    assert placements.json()["placements"] == [{
        "placement": "pdp", "recommendations_served": 1, "impressions": 1, "clicks": 1, "ctr": 1.0,
        "purchases": 0, "revenue": 0.0,
    }]


def test_plan_reports_limits_and_usage(http, seeded):
    db.set_client_plan(seeded.client_id, db.PLAN_FREE)
    body = http.get("/analytics/plan", headers=seeded.secret).json()
    assert (body["plan"], body["plan_name"]) == ("free", "Basic")
    # Not a Shopify shop: the products set the plans apart, no order limit (db.channel_limits).
    assert body["limits"]["monthly_order_limit"] is None and body["limits"]["analytics_detail"] is True
    assert body["limits"]["analytics_window_days"] == 30
    assert body["usage"]["product_count"] == 8 and body["usage"]["product_limit"] == 50
    assert body["usage"]["order_limit"] is None and body["usage"]["order_count"] >= 0
    assert body["usage"]["index_count"] == 1 and body["usage"]["index_limit"] == 1
    assert body["upgrade_url"] == db.UPGRADE_URL
    # Basic, Pro and Pro Max side by side, from the limits the API enforces.
    assert [p["plan"] for p in body["plans"]] == ["free", "pro", "pro_max"]
    assert body["plans"][1]["product_limit"] == db.PLAN_LIMITS[db.PLAN_PRO]["product_limit"]
    assert all(p["monthly_order_limit"] is None for p in body["plans"])
    assert body["workspace"]["id"] and body["workspace"]["name"] and body["workspace"]["created_at"]
    assert body["key"] == {"kind": "secret", "name": None, "hint": None, "scopes": [], "created_at": None}


def test_a_shopify_shop_is_measured_by_its_orders_and_keeps_its_whole_catalog(http, seeded):
    db.set_client_plan(seeded.client_id, db.PLAN_FREE)
    db.link_platform_shop(seeded.client_id, "shopify", "channel-test.myshopify.com")
    try:
        body = http.get("/analytics/plan", headers=seeded.secret).json()
        assert body["limits"]["monthly_order_limit"] == 50
        assert body["usage"]["order_limit"] == 50 and body["usage"]["product_limit"] == db.EARLIER_PRODUCT_LIMIT
        assert body["plans"][1]["monthly_order_limit"] == db.PLAN_LIMITS[db.PLAN_PRO]["monthly_order_limit"]
        assert db.get_client_limits(seeded.client_id)["product_limit"] == db.EARLIER_PRODUCT_LIMIT
    finally:
        db.unlink_platform_shop(seeded.client_id, "shopify")
    # Untied: back to the products, at once (the kept answer is dropped with the link).
    assert db.get_client_limits(seeded.client_id)["product_limit"] == 50
    assert db.get_client_limits(seeded.client_id)["monthly_order_limit"] is None


def test_plan_names_the_developer_key_never_its_value(http, seeded):
    db.set_client_plan(seeded.client_id, db.PLAN_UNLIMITED)
    row, raw = db.create_developer_key(seeded.client_id, "Claude Code", ["analytics:read", "placements:read"])
    body = http.get("/analytics/plan", headers={"X-API-Key": raw}).json()
    assert body["key"]["kind"] == "developer" and body["key"]["name"] == "Claude Code"
    assert body["key"]["hint"] == row["key_hint"] and body["key"]["scopes"] == ["analytics:read", "placements:read"]
    assert raw not in str(body)
    # An account on a plan that isn't offered still sees it next to the offers.
    assert [p["plan"] for p in body["plans"]] == ["free", "pro", "pro_max", "unlimited"]


# --- attribution ----------------------------------------------------------------------------

def test_purchases_and_revenue_are_attributed_per_placement(http, pro):
    _placement(http, pro, "pdp")
    _placement(http, pro, "cart")
    pdp_rec, pdp_items = _recommend(http, pro, "pdp")
    cart_rec, cart_items = _recommend(http, pro, "cart")

    # Credited through the recommendation's placement, even without `placement` on the event.
    _event(http, pro, "purchase", pdp_items[0], pdp_rec, price=30.0, quantity=2)
    _event(http, pro, "purchase", pdp_items[1], pdp_rec, placement="pdp", price=10.5)
    _event(http, pro, "purchase", cart_items[0], cart_rec, placement="cart", price=5)
    # A recommendation with no placement (plain POST /getRec): the purchase's own placement counts.
    plain = http.post("/getRec", headers=pro.public, params=Q, json={"count": 3}).json()
    _event(http, pro, "purchase", plain["items"][0]["item_id"], plain["recommendation_id"], placement="footer", price=7)
    # Not attributable to a recommendation: never counted.
    _event(http, pro, "purchase", pdp_items[0], placement="pdp", price=999)

    rows = {row["placement"]: row for row in http.get("/analytics/placements", headers=pro.secret).json()["placements"]}
    assert (rows["pdp"]["purchases"], rows["pdp"]["revenue"]) == (2, 70.5)
    assert (rows["cart"]["purchases"], rows["cart"]["revenue"]) == (1, 5.0)
    assert (rows["footer"]["purchases"], rows["footer"]["revenue"]) == (1, 7.0)
    assert rows["footer"]["recommendations_served"] == 0
    assert rows["pdp"]["recommendations_served"] == 1

    detail = http.get("/analytics/detail", headers=pro.secret).json()
    assert _money(detail["revenue"]) == {"purchases": 4, "revenue": 82.5}
    assert detail["window_days"] == 30
    assert sum(point["recommendations_served"] for point in detail["timeseries"]) == 3
    # The trend carries the money too: summed over the days, it is the total.
    assert sum(point["purchases"] for point in detail["timeseries"]) == 4
    assert round(sum(point["revenue"] for point in detail["timeseries"]), 2) == 82.5


def test_revenue_says_its_currency_only_when_the_purchases_agree(http, pro):
    _placement(http, pro, "pdp")
    recommendation_id, items = _recommend(http, pro, "pdp")
    paths = ["/analytics/placements", "/analytics/detail", "/analytics/items"]
    assert [http.get(path, headers=pro.secret).json()["currency"] for path in paths] == [None, None, None]

    _event(http, pro, "purchase", items[0], recommendation_id, "pdp", price=12.0, currency="usd")
    _event(http, pro, "purchase", items[1], recommendation_id, "pdp", price=8.0, currency="USD")
    # Not attributed to a recommendation: its currency is not the revenue's.
    _event(http, pro, "purchase", items[2], placement="pdp", price=5.0, currency="EUR")
    assert [http.get(path, headers=pro.secret).json()["currency"] for path in paths] == ["USD", "USD", "USD"]

    # Two currencies in the sums: LIKYLY converts nothing, so it names none.
    _event(http, pro, "purchase", items[2], recommendation_id, "pdp", price=5.0, currency="EUR")
    assert http.get("/analytics/detail", headers=pro.secret).json()["currency"] is None


def test_top_items_are_ranked_by_clicks_then_purchases(http, pro):
    _placement(http, pro, "pdp")
    recommendation_id, items = _recommend(http, pro, "pdp")
    first, second, third = items[0], items[1], items[2]
    for _ in range(2):
        _event(http, pro, "impression", second, recommendation_id, "pdp")
        _event(http, pro, "click", second, recommendation_id, "pdp")
    _event(http, pro, "impression", first, recommendation_id, "pdp")
    _event(http, pro, "click", first, recommendation_id, "pdp")
    _event(http, pro, "purchase", first, recommendation_id, "pdp", price=100.0)
    _event(http, pro, "impression", third, recommendation_id, "pdp")
    _event(http, pro, "click", third, recommendation_id, "pdp")
    # Unattributed click: ignored.
    _event(http, pro, "click", third, placement="pdp")

    body = http.get("/analytics/items", headers=pro.secret, params={"limit": 3}).json()
    ranked = body["items"]
    assert [row["item_id"] for row in ranked] == [second, first, third]
    top = ranked[0]
    assert (top["clicks"], top["impressions"], top["ctr"], top["purchases"], top["recommended"]) == (2, 2, 1.0, 0, 1)
    assert (ranked[1]["purchases"], ranked[1]["revenue"]) == (1, 100.0)
    assert ranked[2]["clicks"] == 1
    titles = {row["item_id"]: row["title"] for row in ranked}
    assert all(titles.values()) and all(row["product_type"] == "shop" for row in ranked)

    everything = http.get("/analytics/items", headers=pro.secret, params={"limit": 50}).json()["items"]
    # Items only recommended (no event) still show, after the ones with activity.
    assert len(everything) == len(items)
    assert all(row["recommended"] == 1 for row in everything)


# --- isolation ------------------------------------------------------------------------------

def test_one_client_never_sees_another_clients_numbers(http, pro):
    _placement(http, pro, "pdp")
    recommendation_id, items = _recommend(http, pro, "pdp")
    _event(http, pro, "impression", items[0], recommendation_id, "pdp")
    _event(http, pro, "click", items[0], recommendation_id, "pdp")
    _event(http, pro, "purchase", items[0], recommendation_id, "pdp", price=50.0)

    other = make_tenant(db.PLAN_PRO)
    http.put("/items/other-1", params=Q, headers=other.secret, json={"title": "Other"})
    # The other client reuses the same recommendation_id on its own events: still nothing leaks.
    _event(http, other, "purchase", "other-1", recommendation_id, price=1000.0)

    summary = http.get("/analytics/summary", headers=other.secret).json()
    assert (summary["recommendations_served"], summary["impressions"], summary["clicks"]) == (0, 0, 0)
    assert http.get("/analytics/placements", headers=other.secret).json()["placements"] == []
    assert _money(http.get("/analytics/detail", headers=other.secret).json()["revenue"]) == {"purchases": 1, "revenue": 1000.0}
    other_items = http.get("/analytics/items", headers=other.secret).json()["items"]
    assert [row["item_id"] for row in other_items] == ["other-1"]
    assert other_items[0]["recommended"] == 0
    assert http.get("/analytics/plan", headers=other.secret).json()["usage"]["product_count"] == 1

    mine = http.get("/analytics/detail", headers=pro.secret).json()["revenue"]
    assert _money(mine) == {"purchases": 1, "revenue": 50.0}
    my_items = http.get("/analytics/items", headers=pro.secret).json()["items"]
    assert "other-1" not in {row["item_id"] for row in my_items}



def test_orders_this_month_group_the_lines_of_one_order(http, seeded):
    """monthly_order_limit counts orders, not product lines: the lines of one order_id are one
    order, and a purchase without an order_id groups with the same visitor's lines of that minute."""
    start = db.month_start()
    before = db.count_orders_since(seeded.client_id, start)
    items = [i["item_id"] for i in http.get("/items", params=Q, headers=seeded.secret).json()[:2]]

    def buy(item, session, order=None):
        payload = {"item_id": item, "session_id": session, "event_id": f"purchase_{uuid.uuid4().hex[:8]}",
                   "properties": {"price": 10.0, **({"order_id": order} if order else {})}}
        assert http.post("/events/purchase", headers=seeded.public, params=Q, json=payload).status_code == 200

    buy(items[0], "s-1", "ORD-A")
    buy(items[1], "s-1", "ORD-A")
    buy(items[0], "s-2", "ORD-B")
    buy(items[0], "s-3")
    buy(items[1], "s-3")
    assert db.count_orders_since(seeded.client_id, start) == before + 3
    assert http.get("/analytics/plan", headers=seeded.secret).json()["usage"]["order_count"] == before + 3


def test_test_orders_are_recorded_but_not_counted(http, seeded):
    """A purchase marked properties.test (a test payment) is kept but left out of the monthly
    orders - also when the mark comes with a repeat of an event_id already recorded unmarked (the
    Shopify pixel's purchase arrives before the app's order webhook, which alone knows it's a test)."""
    start = db.month_start()
    before = db.count_orders_since(seeded.client_id, start)
    item = http.get("/items", params=Q, headers=seeded.secret).json()[0]["item_id"]

    def buy(event_id, order, **extra):
        payload = {"item_id": item, "session_id": f"shopify_order_{order}", "event_id": event_id,
                   "properties": {"price": 10.0, "order_id": order, **extra}}
        response = http.post("/events/purchase", headers=seeded.public, params=Q, json=payload)
        assert response.status_code == 200
        return response.json()

    buy(f"purchase_T1_{uuid.uuid4().hex[:6]}", "T1", test=True)
    assert db.count_orders_since(seeded.client_id, start) == before

    pixel_first = f"purchase_T2_{uuid.uuid4().hex[:6]}"
    buy(pixel_first, "T2")
    assert db.count_orders_since(seeded.client_id, start) == before + 1
    assert buy(pixel_first, "T2", test=True)["duplicate"] is True
    assert db.count_orders_since(seeded.client_id, start) == before

    buy(f"purchase_R1_{uuid.uuid4().hex[:6]}", "R1", test=False)
    assert db.count_orders_since(seeded.client_id, start) == before + 1
    assert http.get("/analytics/plan", headers=seeded.secret).json()["usage"]["order_count"] == before + 1
