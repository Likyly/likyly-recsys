"""The change log of each sync (added / updated with the changed fields / removed / rejected),
the catalogs' last update, and the sites seen calling LIKYLY - what the console's "Connexion au
site" and each catalog's "Synchronisation" tab show."""
import db
import sync_changes
from test_data_sources import FakeResponse

PRODUCTS = [
    {"id": "p1", "name": "Nike Air Zoom", "price": "129.90", "stock": 5},
    {"id": "p2", "name": "Adidas Boston", "price": "159.00", "stock": 0},
]


def _source(http, tenant, page, monkeypatch, product_type):
    monkeypatch.setattr("connectors.rest_api.RestApiConnector._request", lambda self, params: FakeResponse({"products": page["products"]}))
    monkeypatch.setattr("db.SYNC_COOLDOWN_SECONDS", 0)
    created = http.post("/data-sources", headers=tenant.secret, json={
        "name": "rest", "type": "rest_api", "product_type": product_type, "sync_mode": "full",
        "config": {"base_url": "https://example.invalid/products", "items_path": "products"},
        "field_mapping": {"external_id": "id", "title": "name", "price": "price", "stock": "stock"},
    }).json()
    return created["id"]


def _sync(http, tenant, ds_id):
    assert http.post(f"/data-sources/{ds_id}/sync", headers=tenant.secret, json={"mode": "full"}).status_code == 202
    run = http.get(f"/data-sources/{ds_id}/syncs", headers=tenant.secret).json()[0]
    changes = http.get(f"/data-sources/{ds_id}/syncs/{run['id']}/changes", headers=tenant.secret).json()
    return run, {c["external_id"]: c for c in changes}


def test_each_sync_logs_what_it_added_updated_and_removed(http, tenant, monkeypatch):
    page = {"products": [dict(p) for p in PRODUCTS]}
    ds_id = _source(http, tenant, page, monkeypatch, "log1")

    run, changes = _sync(http, tenant, ds_id)
    assert {k: c["action"] for k, c in changes.items()} == {"p1": "added", "p2": "added"}
    assert changes["p1"]["title"] == "Nike Air Zoom"
    assert run["changes"] == {"added": 2, "updated": 0, "removed": 0, "rejected": 0}

    run, changes = _sync(http, tenant, ds_id)  # nothing changed upstream: an empty log
    assert changes == {}
    assert run["changes"] is None

    page["products"] = [{**PRODUCTS[0], "price": "99.00", "stock": 2}]  # p1 repriced, p2 gone
    run, changes = _sync(http, tenant, ds_id)
    assert changes["p1"]["action"] == "updated"
    assert changes["p1"]["fields"] == ["price", "stock"]
    assert changes["p2"] == {"external_id": "p2", "title": "Adidas Boston", "action": "removed", "fields": [], "message": None}
    assert run["changes"] == {"added": 0, "updated": 1, "removed": 1, "rejected": 0}


def test_a_push_logs_its_changes_too(http, tenant):
    created = http.post("/data-sources", headers=tenant.secret, json={"name": "wh", "type": "webhook", "product_type": "log2", "config": {}}).json()
    ds_id, secret = created["id"], created["push_secret"]
    http.put(f"/data-sources/{ds_id}/field-mapping", headers=tenant.secret, json={"mapping": {"external_id": "id", "title": "name"}})
    push = lambda body: http.post(f"/data-sources/{ds_id}/push", headers={"X-Push-Secret": secret}, json=body)

    assert push({"items": [{"id": "w1", "name": "First"}]}).status_code == 200
    assert push({"items": [{"id": "w1", "name": "Renamed"}], "deleted_ids": ["unknown"]}).status_code == 200
    runs = http.get(f"/data-sources/{ds_id}/syncs", headers=tenant.secret).json()
    latest = http.get(f"/data-sources/{ds_id}/syncs/{runs[0]['id']}/changes", headers=tenant.secret).json()
    assert latest == [{"external_id": "w1", "title": "Renamed", "action": "updated", "fields": ["title"], "message": None}]
    assert runs[1]["changes"]["added"] == 1


def test_changes_of_another_workspace_are_not_found(http, tenant, other_tenant, monkeypatch):
    ds_id = _source(http, tenant, {"products": PRODUCTS}, monkeypatch, "log3")
    run, _ = _sync(http, tenant, ds_id)
    assert http.get(f"/data-sources/{ds_id}/syncs/{run['id']}/changes", headers=other_tenant.secret).status_code == 404
    assert http.get(f"/data-sources/{ds_id}/syncs/999999/changes", headers=tenant.secret).status_code == 404


def test_changed_fields_names_only_what_differs():
    before = {"title": "A", "description": None, "properties": {"price": 10, "category": "x", "categories": ["x"], "brand": "B"}}
    assert sync_changes.changed_fields(before, "A", None, {"price": 10, "category": "y", "categories": ["y"], "brand": "B"}) == ["category"]
    assert sync_changes.changed_fields(before, "A2", "new", {"price": 10, "category": "x", "categories": ["x"]}) == ["title", "description", "brand"]


def test_the_log_is_capped_per_run(monkeypatch, tenant):
    monkeypatch.setattr(db, "SYNC_CHANGES_PER_RUN", 3)
    row = db.create_data_source(client_id=tenant.client_id, name="cap", type_="webhook", product_type="log4", config={}, sync_mode="push")
    run_id = db.start_sync_run(row["id"], "push")["id"]
    db.record_sync_changes(row["id"], run_id, [{"external_id": str(i), "action": "added"} for i in range(10)])
    assert len(db.list_sync_changes(row["id"], run_id)) == 3


def test_catalogs_carry_their_last_update(http, api, monkeypatch):
    client_id, secret, _ = db.create_client_for_supabase_user("last-update", "supabase-uid-last-update")
    http.put("/items/a1", params={"data_product_type": "shoes"}, headers={"X-API-Key": secret}, json={"title": "A"})
    api.app.dependency_overrides[api.get_current_supabase_user_id] = lambda: "supabase-uid-last-update"
    try:
        rows = http.get("/clients/me/indexes").json()
    finally:
        api.app.dependency_overrides.pop(api.get_current_supabase_user_id, None)
    assert rows[0]["name"] == "shoes" and rows[0]["last_updated_at"]


def test_sites_seen_calling_with_the_workspace_keys(http, api, monkeypatch):
    client_id, secret, public = db.create_client_for_supabase_user("sites", "supabase-uid-sites")
    monkeypatch.setattr(api, "_INTEGRATION_SEEN", {})
    for origin in ("https://shop.example.com", "http://localhost:3000", "https://www.likyly.com", "null"):
        http.get("/items", params={"data_product_type": "x"}, headers={"X-API-Key": secret, "Origin": origin})
    api.app.dependency_overrides[api.get_current_supabase_user_id] = lambda: "supabase-uid-sites"
    try:
        body = http.get("/clients/me/site-connection").json()
    finally:
        api.app.dependency_overrides.pop(api.get_current_supabase_user_id, None)
    sites = {s["origin"]: s["development"] for s in body["sites"]}
    assert sites == {"https://shop.example.com": False, "http://localhost:3000": True}


def test_site_origin_rules(api):
    assert api.site_origin("https://Shop.Example.com/") == "https://shop.example.com"
    assert api.site_origin("https://admin.likyly.com") is None
    assert api.site_origin("chrome-extension://abc") is None
    assert api.site_origin(None) is None
    assert api._is_development_origin("https://abc.ngrok-free.app")
    assert not api._is_development_origin("https://xp-flightdeck.com")
