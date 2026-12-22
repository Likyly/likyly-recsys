"""data_product_type is optional: explicit always wins; omitted resolves to the account's only
catalog ("default" for a fresh one); several catalogs must be named."""
import pytest

import app as app_module
import db
from conftest import make_tenant


@pytest.fixture(autouse=True)
def _fresh_catalog_cache():
    app_module._catalog_cache.clear()
    yield
    app_module._catalog_cache.clear()


def test_a_fresh_account_needs_no_catalog_parameter_anywhere(http):
    tenant = make_tenant()
    assert http.put("/items/SKU-1", headers=tenant.secret, json={"title": "Red shoe", "description": "running"}).status_code == 201
    assert http.post("/events/view", headers=tenant.public, json={"session_id": "s", "item_id": "SKU-1"}).status_code == 200
    assert db.list_catalogs_for_client(tenant.client_id) == ["default"]
    response = http.post("/getRec", headers=tenant.public, json={"count": 3})
    assert response.status_code == 200 and [i["item_id"] for i in response.json()["items"]] == ["SKU-1"]
    assert http.get("/items/SKU-1", headers=tenant.secret).json()["title"] == "Red shoe"
    # and "default" is just a name: passing it explicitly is the same catalog
    assert http.get("/items/SKU-1", params={"data_product_type": "default"}, headers=tenant.secret).status_code == 200


def test_an_account_with_one_existing_catalog_uses_it_when_omitted(http):
    """An integration that always said data_product_type=movies and forgets it does not silently
    read an empty "default" catalog."""
    tenant = make_tenant()
    http.put("/items/1", params={"data_product_type": "movies"}, headers=tenant.secret, json={"title": "Alien"})
    assert http.get("/items/1", headers=tenant.secret).json()["title"] == "Alien"
    assert http.get("/items", headers=tenant.secret).headers["x-total-count"] == "1"


def test_an_events_only_account_counts_as_having_that_catalog(http):
    tenant = make_tenant()
    http.post("/events/purchase", params={"data_product_type": "movies"}, headers=tenant.public, json={"user_id": "u", "item_id": "1"})
    http.post("/events/purchase", headers=tenant.public, json={"user_id": "u", "item_id": "2"})  # omitted -> movies
    assert db.list_catalogs_for_client(tenant.client_id) == ["movies"]


def test_several_catalogs_must_be_named_and_only_the_secret_key_is_told_which(http):
    tenant = make_tenant()
    for catalog in ("shop", "blog"):
        http.put("/items/a", params={"data_product_type": catalog}, headers=tenant.secret, json={"title": catalog})
    response = http.get("/items/a", headers=tenant.secret)
    assert response.status_code == 422 and "several catalogs (blog, shop)" in response.json()["detail"]  # the owner's server: which ones
    public = http.post("/getRec", headers=tenant.public, json={})
    assert public.status_code == 422 and "several catalogs" in public.text
    assert "shop" not in public.text and "blog" not in public.text  # a public key must not learn catalog names
    assert http.get("/items/a", params={"data_product_type": "blog"}, headers=tenant.secret).json()["title"] == "blog"


def test_explicit_always_wins_even_with_one_catalog(http):
    tenant = make_tenant()
    http.put("/items/a", params={"data_product_type": "shop"}, headers=tenant.secret, json={"title": "in shop"})
    assert http.get("/items/a", params={"data_product_type": "other"}, headers=tenant.secret).status_code == 404


def test_authentication_still_comes_first(http):
    tenant = make_tenant()
    assert http.get("/items").status_code == 401
    assert http.get("/items", headers={"X-API-Key": "nope"}).status_code == 401
    assert http.get("/items", headers=tenant.public).status_code == 403  # public key on a secret route


def test_an_invalid_catalog_name_is_still_rejected(http):
    tenant = make_tenant()
    assert http.get("/items", params={"data_product_type": "bad name!"}, headers=tenant.secret).status_code == 422


def test_account_routes_authenticated_by_jwt_keep_the_parameter_required(http, api):
    """/clients/me/* are not API-key routes: no key to resolve a catalog from."""
    for route in api.iter_api_routes(api.app.routes):
        if route.path.startswith("/clients/me") and any(p.name == "data_product_type" for p in route.dependant.query_params):
            assert next(p for p in route.dependant.query_params if p.name == "data_product_type").field_info.is_required(), route.path


def test_openapi_documents_the_parameter_as_optional(http):
    schema = http.get("/openapi.json").json()
    for path in ("/getRec", "/items", "/events/{event_type}"):
        for operation in schema["paths"][path].values():
            parameter = next(p for p in operation["parameters"] if p["name"] == "data_product_type")
            assert parameter.get("required") is False and "optional" in parameter["description"].lower()


def test_a_catalog_emptied_from_the_console_does_not_make_the_live_one_ambiguous(http):
    # Production: the console's "delete catalog" removed running-shoes' items but kept its events,
    # so the account still counted two catalogs and every view, impression and click a Shopify
    # theme sent without data_product_type was a 422 - recommendations were served, nothing tracked.
    tenant = make_tenant()
    http.put("/items/RUN-1", params={"data_product_type": "running-shoes"}, headers=tenant.secret, json={"title": "Shoe"})
    http.post("/events/view", params={"data_product_type": "running-shoes"}, headers=tenant.public, json={"session_id": "s", "item_id": "RUN-1"})
    db.delete_catalog(tenant.client_id, "running-shoes")
    http.put("/items/1551", params={"data_product_type": "likyly-sandbox"}, headers=tenant.secret, json={"title": "2001"})
    app_module._catalog_cache.clear()
    assert set(db.list_catalogs_for_client(tenant.client_id)) == {"running-shoes", "likyly-sandbox"}

    for event in ("view", "impression", "click"):
        response = http.post(f"/events/{event}", headers=tenant.public, json={"session_id": "s", "item_id": "1551"})
        assert response.status_code == 200, response.text
    assert http.get("/items/1551", headers=tenant.secret).json()["title"] == "2001"


def test_a_developer_key_reads_a_few_items_to_show_example_pages_never_the_public_key(http):
    # `npx @likyly/wizard pages` builds one example URL per page type from real items, with the
    # developer key the wizard wrote - not the secret key, which it never holds.
    tenant = make_tenant()
    http.put("/items/aerolune", params={"data_product_type": "likyly-sandbox"}, headers=tenant.secret, json={"title": "Aerolune", "properties": {"url": "aerolune-swift-ultra-3"}})
    _, agent = db.create_developer_key(tenant.client_id, "wizard", ["sources:read", "placements:read", "analytics:read"])
    _, plugin = db.create_developer_key(tenant.client_id, "plugin", ["analytics:read"])

    listed = http.get("/items", params={"limit": 1}, headers={"X-API-Key": agent})  # catalog omitted: resolved for this key too
    assert listed.status_code == 200, listed.text
    assert listed.json()[0]["item_id"] == "aerolune" and listed.json()[0]["properties"]["url"] == "aerolune-swift-ultra-3"
    assert listed.headers["x-total-count"] == "1"
    assert http.get("/items", headers={"X-API-Key": plugin}).status_code == 403
    assert http.get("/items", headers=tenant.public).status_code == 403
    assert http.put("/items/x", headers={"X-API-Key": agent}, json={"title": "no"}).status_code in (401, 403), "read-only"
