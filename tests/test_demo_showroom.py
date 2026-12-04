"""The prospects' demo workspace: read-only for its account, filled with made-up traffic."""
import uuid
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from sqlalchemy import text

import app as app_module
import db
import demo_showroom


def _token(sub: str, **claims) -> str:
    # Shaped like a Supabase access token; the routes' own verification is stubbed below.
    return jwt.encode({"sub": sub, **claims}, "not-the-real-key", algorithm="HS256")


@pytest.fixture
def accounts(monkeypatch):
    """A read-only demo account and an ordinary one, each with a workspace."""
    demo, regular = f"demo-{uuid.uuid4().hex[:6]}", f"user-{uuid.uuid4().hex[:6]}"
    monkeypatch.setattr(app_module, "_decode_supabase_jwt", lambda authorization: jwt.decode(
        authorization.split(" ", 1)[1], options={"verify_signature": False}) | {"email": "x@example.com"})
    demo_id, _, _ = db.create_client_for_supabase_user(name=f"li_{uuid.uuid4().hex[:16]}", supabase_user_id=demo)
    db.create_client_for_supabase_user(name=f"li_{uuid.uuid4().hex[:16]}", supabase_user_id=regular)
    db.set_client_read_only(demo_id, True)
    monkeypatch.setattr(app_module, "_read_only_users", (0.0, frozenset()))  # forget the cached set
    return {
        "demo": {"Authorization": f"Bearer {_token(demo)}"},
        "regular": {"Authorization": f"Bearer {_token(regular)}"},
        "demo_id": demo_id,
    }


def test_the_demo_account_can_read_and_sign_in(http, accounts):
    me = http.get("/clients/me", headers=accounts["demo"])
    assert me.status_code == 200
    assert me.json()["read_only"] is True
    assert http.post("/clients/me", headers=accounts["demo"]).status_code == 200
    workspaces = http.get("/clients/me/workspaces", headers=accounts["demo"]).json()
    assert [w["read_only"] for w in workspaces] == [True]


@pytest.mark.parametrize("method, path, body", [
    ("PATCH", "/clients/me", {"display_name": "Mine now"}),
    ("POST", "/clients/me/regenerate-secret-key", None),
    ("POST", "/clients/me/workspaces", None),
    ("POST", "/clients/me/developer-keys", {"name": "x", "scopes": ["analytics:read"]}),
    ("DELETE", "/clients/me/account", {"confirmation": "x@example.com"}),
])
def test_every_change_by_the_demo_account_is_refused(http, accounts, method, path, body):
    response = http.request(method, path, headers={**accounts["demo"], "Accept-Language": "en"}, json=body)
    assert response.status_code == 403
    assert "Demo account" in response.json()["detail"]
    assert db.get_client_self_by_id(accounts["demo_id"])["display_name"] is None


def test_the_refusal_reaches_the_browser(http, accounts):
    # Without the CORS headers a browser shows "network error" instead of the message.
    response = http.patch("/clients/me", headers={**accounts["demo"], "Origin": "https://www.likyly.com"}, json={"display_name": "x"})
    assert response.status_code == 403
    assert response.headers.get("access-control-allow-origin") == "*"


def test_the_demo_account_may_train_the_model(http, accounts):
    response = http.post("/clients/me/generateModel?data_product_type=paris-running", headers=accounts["demo"])
    assert response.status_code != 403


def test_the_refusal_speaks_french_by_default(http, accounts):
    response = http.patch("/clients/me", headers=accounts["demo"], json={"display_name": "x"})
    assert response.status_code == 403
    assert "Compte de démonstration" in response.json()["detail"]


def test_an_assistant_connected_with_the_demo_account_cannot_change_anything(http, accounts):
    oauth = {"X-API-Key": accounts["demo"]["Authorization"].split(" ", 1)[1]}
    response = http.post("/placements", headers=oauth, json={"slug": "x", "name": "x"})
    assert response.status_code == 403
    assert db.get_placement(accounts["demo_id"], "x") is None


def test_other_accounts_are_not_affected(http, accounts):
    http.post("/clients/me", headers=accounts["regular"])
    response = http.patch("/clients/me", headers=accounts["regular"], json={"display_name": "Acme"})
    assert response.status_code == 200
    assert response.json()["read_only"] is False


def test_an_hour_of_traffic_is_deterministic_and_coherent():
    hour = datetime(2026, 11, 28, 19, tzinfo=timezone.utc)
    recs, events = demo_showroom.generate_hour(hour)
    assert (recs, events) == demo_showroom.generate_hour(hour)
    assert recs, "an evening hour has traffic"
    rec_ids = {r["recommendation_id"] for r in recs}
    slugs = {p[0] for p in demo_showroom.PLACEMENTS}
    for event in events:
        assert hour <= event["at"] < hour + timedelta(hours=1)
        if event.get("recommendation_id"):
            assert event["recommendation_id"] in rec_ids and event["placement"] in slugs
    assert all(r["created_at"].hour == 19 for r in recs)
    assert {e["type"] for e in events} >= {db.IMPRESSION, db.CLICK, db.VIEW}


def test_the_workspace_gets_a_catalog_placements_and_history(http, monkeypatch):
    monkeypatch.setattr(demo_showroom, "HISTORY_DAYS", 3)
    sub = f"showroom-{uuid.uuid4().hex[:6]}"
    client_id = demo_showroom.ensure_workspace(sub, "demo-shop@example.com")
    assert demo_showroom.ensure_workspace(sub, "demo-shop@example.com") == client_id
    db.set_client_plan(client_id, db.PLAN_PRO)
    db.set_client_read_only(client_id, True)
    demo_showroom.seed_catalog(client_id)
    demo_showroom.seed_placements(client_id)
    demo_showroom.seed_placements(client_id)  # again: nothing duplicated, nothing fails
    demo_showroom.seed_shopify(client_id)
    demo_showroom.seed_shopify(client_id)
    assert [p["slug"] for p in db.list_placements(client_id)] == demo_showroom._DISPLAY_ORDER
    assert demo_showroom._DISPLAY_ORDER[0] == "shopify-for-you", "the home page's Recommended for you comes first"
    similar = db.get_placement(client_id, "shopify-product-similar")
    assert similar["business_rules"]["exclude_current_item"] is True and similar["product_type"] == demo_showroom.CATALOG
    assert db.get_client_self_by_id(client_id)["shopify_shop"] == demo_showroom.SHOPIFY_SHOP
    assert [k["name"] for k in db.list_site_public_keys(client_id)] == [demo_showroom.PIXEL_KEY_NAME]
    assert db.catalog_labels(client_id) == {demo_showroom.CATALOG: demo_showroom.CATALOG_LABEL}

    now = datetime.now(timezone.utc)
    written = demo_showroom.refresh(client_id, now=now)
    assert written > 48
    assert demo_showroom.refresh(client_id, now=now) == 0
    with db.SessionLocal() as session:  # the recent hours written again: nothing twice
        twice = session.execute(text(
            "SELECT count(*) FROM (SELECT event_id FROM interactions WHERE client_id = :c GROUP BY event_id HAVING count(*) > 1) d"
        ), {"c": client_id}).scalar()
        assert twice == 0
        latest = session.execute(text("SELECT max(created_at) FROM recommendations WHERE client_id = :c"), {"c": client_id}).scalar()
    assert now - latest < timedelta(hours=1), "the dashboard ends now, not hours ago"
    with db.engine.connect() as other:  # another refresh under way: nothing done, and it says so
        other.execute(text("SELECT pg_advisory_lock(:key)"), {"key": demo_showroom._LOCK_KEY})
        assert demo_showroom.refresh(client_id, now=now) is None
        other.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": demo_showroom._LOCK_KEY})
    assert demo_showroom.showroom_client_id() is not None

    monkeypatch.setattr(app_module, "_decode_supabase_jwt", lambda authorization: {"sub": sub, "email": "demo-shop@example.com"})
    headers = {"Authorization": "Bearer x"}
    demo_showroom.backdate_workspace(client_id)
    for slug in demo_showroom._DISPLAY_ORDER:  # no placement looks broken
        health = http.get(f"/clients/me/placements/{slug}/health", headers=headers).json()
        assert "public_key_rotated" not in [c["name"] for c in health["checks"]], slug
    detail = http.get("/clients/me/analytics/detail", headers=headers).json()
    assert detail["totals"]["recommendations_served"] > 100
    assert detail["totals"]["clicks"] > 0 and detail["totals"]["revenue"] > 0
    assert {row["placement"] for row in detail["by_placement"]} == {p[0] for p in demo_showroom.PLACEMENTS}
    assert all(item["title"] for item in detail["top_items"])
    usage = http.get("/clients/me/usage", headers=headers).json()
    assert usage["product_count"] == len(demo_showroom.PRODUCTS) + len(demo_showroom.SHORTS)
    with db.SessionLocal() as session:  # the shorts are browsed and bought too, in the same catalog
        shorts = dict(session.execute(text(
            "SELECT i.event_type, count(*) FROM interactions i JOIN id_map m ON m.client_id = i.client_id"
            " AND m.product_type = i.product_type AND m.internal_id = i.work_id AND m.kind = :kind"
            " WHERE i.client_id = :c AND i.product_type = :p AND m.external_id LIKE 'SHO-%' GROUP BY i.event_type"
        ), {"c": client_id, "p": demo_showroom.CATALOG, "kind": db.KIND_ITEM}).all())
    assert shorts.get(db.VIEW, 0) > 50 and shorts.get(db.PURCHASE, 0) > 0


def test_the_traffic_goes_to_the_products_the_store_sent(monkeypatch):
    """Once the LIKYLY app sent the store's products (Shopify ids), the traffic is written on
    those ids, found by handle; the made-up store's catalogs and blocks are gone."""
    import ingestion
    from schemas import ItemImportEntry
    monkeypatch.setattr(demo_showroom, "HISTORY_DAYS", 1)
    client_id, _, _ = db.create_client_for_supabase_user(name=f"li_{uuid.uuid4().hex[:16]}", supabase_user_id=f"s-{uuid.uuid4().hex[:6]}")
    db.set_client_read_only(client_id, True)
    db.set_client_plan(client_id, db.PLAN_PRO)
    ingestion.upsert_items_batch(client_id, "running", [ItemImportEntry(item_id="RUN-001", title="Old", properties={})])
    db.save_catalog(client_id, "running", "Chaussures de running")
    shopify_ids = {pid: str(9_000_000_000 + n) for n, (pid, *_rest) in enumerate(demo_showroom.PRODUCTS + demo_showroom.SHORTS)}
    outcome = ingestion.upsert_items_batch(client_id, demo_showroom.CATALOG, [
        ItemImportEntry(item_id=shopify_ids[pid], title=title, properties={"type": "product", "handle": demo_showroom.handle_of(title), "in_stock": True})
        for pid, title, *_rest in demo_showroom.PRODUCTS + demo_showroom.SHORTS
    ])
    assert outcome.succeeded == len(shopify_ids), outcome.errors
    assert demo_showroom.shop_item_ids(client_id) == shopify_ids

    demo_showroom.drop_made_up_store(client_id)
    demo_showroom.seed_catalog(client_id)  # the store sent them: no demo copy
    demo_showroom.seed_placements(client_id)
    assert demo_showroom.refresh(client_id) > 0
    assert db.list_catalog_names(client_id) == [demo_showroom.CATALOG]
    with db.SessionLocal() as session:
        written = {r[0] for r in session.execute(text(
            "SELECT DISTINCT m.external_id FROM interactions i JOIN id_map m ON m.client_id = i.client_id"
            " AND m.product_type = i.product_type AND m.internal_id = i.work_id AND m.kind = :kind WHERE i.client_id = :c"
        ), {"c": client_id, "kind": db.KIND_ITEM}).all()}
        shown = {i for r in session.execute(text("SELECT item_ids FROM recommendations WHERE client_id = :c"), {"c": client_id}).all() for i in r[0]}
    assert written and written <= set(shopify_ids.values())
    assert shown and shown <= set(shopify_ids.values())
