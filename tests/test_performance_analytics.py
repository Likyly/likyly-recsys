"""GET /clients/me/analytics/summary and /detail - the "Performance" page's data, Free vs Pro.

Self-service (Supabase-session) only; same fake-JWT technique as test_workspace.py.
"""
import uuid
from datetime import date, timedelta

import pytest

import app as app_module
import db


def _money(revenue: dict) -> dict:
    """purchases and revenue (the confirmed share is tested in test_public_key_events.py)."""
    return {k: revenue[k] for k in ("purchases", "revenue")}



@pytest.fixture
def workspace(monkeypatch, http):
    uid = f"supabase-user-analytics-{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(app_module, "_decode_supabase_jwt", lambda authorization: {"sub": uid, "email": "analytics@example.com"})
    auth = {"Authorization": "Bearer fake"}
    created = http.post("/clients/me", headers=auth).json()
    secret = {"X-API-Key": created["secret_key"]}
    # "popular" (the auto-strategy's fallback with no signals) needs at least one catalog item
    # to actually return something for _seed_activity's recommend call to attribute events to.
    item = http.put("/items/sku-1", params={"data_product_type": "shop"}, headers=secret, json={"title": "Chaussure", "properties": {"price": 29.9}})
    assert item.status_code == 201, item.text
    return {"auth": auth, "secret": secret, "public": {"X-API-Key": created["public_key"]}, "client_id": created["client_id"]}


def _create_placement(http, secret, slug="pdp-related", **overrides):
    body = {
        "slug": slug, "name": "Related products", "context_type": "product_page",
        "product_type": "shop", "limit": 4, "strategy": "auto",
        "signals": {"required": [], "optional": ["session_id"]},
        **overrides,
    }
    response = http.post("/placements", headers=secret, json=body)
    assert response.status_code == 201, response.text
    return response.json()


def _seed_activity(http, public, slug):
    # One recommend call, one impression, one click, one attributed purchase.
    recommend = http.post(f"/placements/{slug}/recommend", headers=public, json={"context": {"session_id": "sess_1"}})
    assert recommend.status_code == 200, recommend.text
    recommendation_id = recommend.json()["recommendation_id"]
    item_id = recommend.json()["items"][0]["item_id"]

    for event_type in ("impression", "click"):
        r = http.post(
            f"/events/{event_type}", headers=public,
            params={"data_product_type": "shop"},
            json={"item_id": item_id, "session_id": "sess_1", "placement": slug, "recommendation_id": recommendation_id},
        )
        assert r.status_code == 200, r.text

    r = http.post(
        "/events/purchase", headers=public, params={"data_product_type": "shop"},
        json={
            "item_id": item_id, "session_id": "sess_1", "placement": slug, "recommendation_id": recommendation_id,
            "event_id": f"purchase_{uuid.uuid4().hex[:8]}", "properties": {"price": 29.9},
        },
    )
    assert r.status_code == 200, r.text


def test_summary_reflects_seeded_activity(http, workspace):
    _create_placement(http, workspace["secret"])
    _seed_activity(http, workspace["public"], "pdp-related")

    response = http.get("/clients/me/analytics/summary", headers=workspace["auth"])
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["recommendations_served"] == 1
    assert body["impressions"] == 1
    assert body["clicks"] == 1
    assert body["ctr"] == 1.0


def test_free_plan_summary_window_is_clamped_to_thirty_days(http, workspace):
    db.set_client_plan(workspace["client_id"], db.PLAN_FREE)
    today = date.today()
    start = today - timedelta(days=89)
    response = http.get("/clients/me/analytics/summary", params={"start": start.isoformat(), "end": today.isoformat()}, headers=workspace["auth"])
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["end"] == today.isoformat()
    assert date.fromisoformat(body["start"]) == today - timedelta(days=29)  # pushed forward to a 30-day span


def test_pro_plan_summary_window_can_go_up_to_ninety_days(http, workspace):
    db.set_client_plan(workspace["client_id"], db.PLAN_PRO)
    today = date.today()
    start = today - timedelta(days=89)
    response = http.get("/clients/me/analytics/summary", params={"start": start.isoformat(), "end": today.isoformat()}, headers=workspace["auth"])
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["start"] == start.isoformat()
    assert body["end"] == today.isoformat()


def test_summary_defaults_to_last_seven_days_with_no_dates_given(http, workspace):
    today = date.today()
    response = http.get("/clients/me/analytics/summary", headers=workspace["auth"])
    body = response.json()
    assert body["end"] == today.isoformat()
    assert date.fromisoformat(body["start"]) == today - timedelta(days=6)


def test_a_past_date_range_is_honored_not_just_the_last_n_days(http, workspace):
    # start/end past-dated relative to today - not seeded activity, just confirms the endpoint
    # actually uses the requested window instead of always defaulting to "now".
    db.set_client_plan(workspace["client_id"], db.PLAN_PRO)
    today = db.utcnow().date()
    start, end = ((today - timedelta(days=n)).isoformat() for n in (60, 50))
    response = http.get("/clients/me/analytics/summary", params={"start": start, "end": end}, headers=workspace["auth"])
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["start"], body["end"]) == (start, end)
    assert body["recommendations_served"] == 0  # nothing happened then for this brand-new tenant


@pytest.mark.parametrize("plan, days", [(db.PLAN_FREE, 30), (db.PLAN_PRO, 90), (db.PLAN_PRO_MAX, 365)])
def test_days_older_than_the_plans_history_cannot_be_read(http, workspace, plan, days):
    # The history is the last 30, 90 or 365 days counted from today: asking for an older period
    # doesn't slide the window back in time.
    db.set_client_plan(workspace["client_id"], plan)
    today = db.utcnow().date()
    oldest = (today - timedelta(days=days - 1)).isoformat()
    asked = {"start": (today - timedelta(days=days + 40)).isoformat(), "end": (today - timedelta(days=days + 10)).isoformat()}
    body = http.get("/clients/me/analytics/summary", params=asked, headers=workspace["auth"]).json()
    assert (body["start"], body["end"]) == (oldest, oldest)


def test_detail_with_revenue_is_free(http, workspace):
    db.set_client_plan(workspace["client_id"], db.PLAN_FREE)
    _create_placement(http, workspace["secret"])
    _seed_activity(http, workspace["public"], "pdp-related")
    response = http.get("/clients/me/analytics/detail", headers=workspace["auth"])
    assert response.status_code == 200, response.text
    body = response.json()
    assert _money(body["revenue"]) == {"purchases": 1, "revenue": 29.9}
    assert body["admin_view"] is False


def test_detail_reports_timeseries_by_placement_and_revenue_on_pro(http, workspace):
    db.set_client_plan(workspace["client_id"], db.PLAN_PRO)
    _create_placement(http, workspace["secret"])
    _seed_activity(http, workspace["public"], "pdp-related")

    response = http.get("/clients/me/analytics/detail", headers=workspace["auth"])
    assert response.status_code == 200, response.text
    body = response.json()

    assert len(body["timeseries"]) == 1
    today = body["timeseries"][0]
    assert (today["recommendations_served"], today["impressions"], today["clicks"]) == (1, 1, 1)

    assert (today["purchases"], today["revenue"]) == (1, 29.9)

    assert body["by_placement"] == [
        {"placement": "pdp-related", "recommendations_served": 1, "impressions": 1, "clicks": 1, "ctr": 1.0, "purchases": 1, "revenue": 29.9}
    ]

    assert _money(body["revenue"]) == {"purchases": 1, "revenue": 29.9}
    assert body["totals"] == {"recommendations_served": 1, "impressions": 1, "clicks": 1, "ctr": 1.0, "purchases": 1, "revenue": 29.9}
    assert body["placement"] is None

    [item] = body["top_items"]
    assert (item["item_id"], item["title"], item["clicks"], item["purchases"]) == ("sku-1", "Chaussure", 1, 1)


def test_detail_previous_period_is_the_same_length_just_before(http, workspace):
    db.set_client_plan(workspace["client_id"], db.PLAN_PRO)
    _create_placement(http, workspace["secret"])
    _seed_activity(http, workspace["public"], "pdp-related")
    today = date.today()

    # This week: the activity is in it, the week before is empty.
    body = http.get("/clients/me/analytics/detail", params={"start": (today - timedelta(days=6)).isoformat(), "end": today.isoformat()}, headers=workspace["auth"]).json()
    assert (body["previous"]["start"], body["previous"]["end"]) == ((today - timedelta(days=13)).isoformat(), (today - timedelta(days=7)).isoformat())
    assert body["previous"]["clicks"] == 0 and body["totals"]["clicks"] == 1

    # Last week, seen from next week: the activity moves to "previous".
    later = today + timedelta(days=7)
    body = http.get("/clients/me/analytics/detail", params={"start": (later - timedelta(days=6)).isoformat(), "end": later.isoformat()}, headers=workspace["auth"]).json()
    assert body["previous"]["clicks"] == 1 and body["previous"]["revenue"] == 29.9
    assert body["totals"]["clicks"] == 0


def test_detail_compares_with_any_earlier_period_of_the_same_length_figure_by_figure(http, workspace):
    db.set_client_plan(workspace["client_id"], db.PLAN_PRO)
    _create_placement(http, workspace["secret"])
    _seed_activity(http, workspace["public"], "pdp-related")
    today = date.today()

    # Next week compared with this week, chosen by its first day: the activity is on the compared side.
    start, end = today + timedelta(days=14), today + timedelta(days=20)
    body = http.get("/clients/me/analytics/detail", params={
        "start": start.isoformat(), "end": end.isoformat(), "compare_start": (today - timedelta(days=3)).isoformat(),
    }, headers=workspace["auth"]).json()
    previous = body["previous"]
    assert (previous["start"], previous["end"]) == ((today - timedelta(days=3)).isoformat(), (today + timedelta(days=3)).isoformat())
    assert previous["clicks"] == 1 and body["totals"]["clicks"] == 0
    assert [(p["date"], p["clicks"]) for p in previous["timeseries"]] == [(today.isoformat(), 1)]
    assert [(row["placement"], row["clicks"]) for row in previous["by_placement"]] == [("pdp-related", 1)]
    assert previous["top_items"][0]["clicks"] == 1

    # A compared period overlapping the one shown is cut at the day before it.
    body = http.get("/clients/me/analytics/detail", params={
        "start": start.isoformat(), "end": end.isoformat(), "compare_start": (start - timedelta(days=2)).isoformat(),
    }, headers=workspace["auth"]).json()
    assert body["previous"]["end"] == (start - timedelta(days=1)).isoformat()


def test_detail_placement_filter_narrows_totals_and_trend_not_the_breakdown(http, workspace):
    db.set_client_plan(workspace["client_id"], db.PLAN_PRO)
    _create_placement(http, workspace["secret"])
    _create_placement(http, workspace["secret"], slug="cart-cross-sell", context_type="cart")
    _seed_activity(http, workspace["public"], "pdp-related")
    _seed_activity(http, workspace["public"], "cart-cross-sell")

    every = http.get("/clients/me/analytics/detail", headers=workspace["auth"]).json()
    assert every["totals"]["purchases"] == 2

    body = http.get("/clients/me/analytics/detail", params={"placement": "cart-cross-sell"}, headers=workspace["auth"]).json()
    assert body["placement"] == "cart-cross-sell"
    assert (body["totals"]["recommendations_served"], body["totals"]["clicks"], body["totals"]["purchases"]) == (1, 1, 1)
    assert _money(body["revenue"]) == {"purchases": 1, "revenue": 29.9}
    assert sum(p["clicks"] for p in body["timeseries"]) == 1
    assert {row["placement"] for row in body["by_placement"]} == {"pdp-related", "cart-cross-sell"}


def test_unattributed_purchases_are_excluded_from_revenue(http, workspace):
    # A purchase with no recommendation_id (not driven by a recommendation) must not count.
    db.set_client_plan(workspace["client_id"], db.PLAN_PRO)

    r = http.post(
        "/events/purchase", headers=workspace["public"], params={"data_product_type": "shop"},
        json={"item_id": "sku-1", "session_id": "sess_2", "event_id": f"purchase_{uuid.uuid4().hex[:8]}", "properties": {"price": 500}},
    )
    assert r.status_code == 200, r.text

    response = http.get("/clients/me/analytics/detail", headers=workspace["auth"])
    assert _money(response.json()["revenue"]) == {"purchases": 0, "revenue": 0.0}


def test_requires_a_session(http):
    assert http.get("/clients/me/analytics/summary").status_code == 401
    assert http.get("/clients/me/analytics/detail").status_code == 401


def test_an_admin_sees_the_real_pro_detail_of_a_free_workspace(http, workspace, monkeypatch):
    """A LIKYLY admin (app_metadata.is_admin) looking at a Free workspace gets Pro's depth -
    Pro's 90-day window instead of Free's 30 - flagged admin_view."""
    _create_placement(http, workspace["secret"])
    _seed_activity(http, workspace["public"], "pdp-related")
    assert db.get_client_plan(workspace["client_id"]) == "free"
    uid = app_module._decode_supabase_jwt("Bearer fake")["sub"]
    monkeypatch.setattr(app_module, "_decode_supabase_jwt", lambda authorization: {"sub": uid, "email": "analytics@example.com", "app_metadata": {"is_admin": True}})

    detail = http.get("/clients/me/analytics/detail", headers=workspace["auth"])
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["admin_view"] is True
    assert _money(body["revenue"]) == {"purchases": 1, "revenue": 29.9}

    today = date.today()
    summary = http.get("/clients/me/analytics/summary", headers=workspace["auth"], params={"start": (today - timedelta(days=59)).isoformat(), "end": today.isoformat()}).json()
    assert summary["start"] == (today - timedelta(days=59)).isoformat(), "Pro's 90-day window, not Free's 30"


def test_a_pro_workspace_is_not_an_admin_view(http, workspace):
    db.set_client_plan(workspace["client_id"], "pro")
    assert http.get("/clients/me/analytics/detail", headers=workspace["auth"]).json()["admin_view"] is False
