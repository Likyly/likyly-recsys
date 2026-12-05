"""Connector-level unit tests - pagination, incremental checkpoints, retry, and field
mapping, exercised directly against the connectors package (no HTTP API, no database)."""
import pytest
import requests

from connectors import ConnectorError, NotSupported
from connectors.field_mapping import apply_mapping, resolve_path, suggest_mapping
from connectors.rest_api import RestApiConnector


class FakeResponse:
    def __init__(self, payload, status_code=200, links=None):
        self._payload = payload
        self.status_code = status_code
        self.ok = 200 <= status_code < 300
        self.links = links or {}
        self.text = str(payload)

    def json(self):
        return self._payload


def test_resolve_path_handles_missing_keys_and_indices():
    record = {"variants": [{"price": "9.99"}]}
    assert resolve_path(record, "variants[0].price") == "9.99"
    assert resolve_path(record, "variants[5].price") is None
    assert resolve_path(record, "nope") is None
    assert resolve_path(record, None) is None


def test_apply_mapping_requires_external_id_and_title():
    with pytest.raises(ValueError):
        apply_mapping({"name": "x"}, {"external_id": "id", "title": "name"})


def test_suggest_mapping_picks_shopify_shaped_defaults():
    sample = [{"id": 1, "title": "Shirt", "body_html": "desc", "product_type": "apparel", "variants": [{"price": "10.00"}]}]
    mapping = suggest_mapping(sample)
    assert mapping["external_id"] == "id"
    assert mapping["title"] == "title"
    assert mapping["description"] == "body_html"
    assert mapping["category"] == "product_type"
    assert mapping["price"] == "variants[0].price"


def test_rest_api_page_pagination_stops_on_short_page(monkeypatch):
    pages = [
        [{"id": str(i)} for i in range(3)],   # page 1: full (page_size=3) -> keep going
        [{"id": "3"}],                          # page 2: short -> last page
    ]

    def fake_request(self, params):
        page_num = params.get("page", 1)
        return FakeResponse({"items": pages[page_num - 1]})

    monkeypatch.setattr(RestApiConnector, "_request", fake_request)
    connector = RestApiConnector(
        {"base_url": "https://x.invalid", "items_path": "items", "pagination": {"type": "page", "page_size": 3}},
        {},
    )
    seen = [record for page in connector.full_sync(None) for record in page.raw_records]
    assert [r["id"] for r in seen] == ["0", "1", "2", "3"]


def test_rest_api_cursor_pagination_follows_next_cursor(monkeypatch):
    pages = {
        None: {"items": [{"id": "a"}], "next_cursor": "c2"},
        "c2": {"items": [{"id": "b"}], "next_cursor": None},
    }

    def fake_request(self, params):
        return FakeResponse(pages[params.get("cursor")])

    monkeypatch.setattr(RestApiConnector, "_request", fake_request)
    connector = RestApiConnector(
        {"base_url": "https://x.invalid", "items_path": "items", "pagination": {"type": "cursor", "next_cursor_path": "next_cursor"}},
        {},
    )
    seen = [record for page in connector.full_sync(None) for record in page.raw_records]
    assert [r["id"] for r in seen] == ["a", "b"]


def test_incremental_sync_seeds_updated_since_from_checkpoint(monkeypatch):
    captured_params = []

    def fake_request(self, params):
        captured_params.append(dict(params))
        return FakeResponse({"items": []})

    monkeypatch.setattr(RestApiConnector, "_request", fake_request)
    connector = RestApiConnector(
        {"base_url": "https://x.invalid", "items_path": "items", "updated_since_param": "updated_since"},
        {},
    )
    list(connector.incremental_sync({"last_updated_since": "2024-01-01T00:00:00Z"}))
    assert captured_params[0]["updated_since"] == "2024-01-01T00:00:00Z"


def test_incremental_sync_not_supported_without_config():
    connector = RestApiConnector({"base_url": "https://x.invalid"}, {})
    with pytest.raises(NotSupported):
        list(connector.incremental_sync({}))


def test_bad_auth_raises_connector_error_not_a_crash(monkeypatch):
    def fake_request(self, params):
        return FakeResponse({}, status_code=401)

    monkeypatch.setattr(RestApiConnector, "_request", fake_request)
    connector = RestApiConnector({"base_url": "https://x.invalid"}, {})
    result = connector.test_connection()
    assert result.ok is False
    assert "reject" in result.message.lower() or "401" in result.message


def test_transient_network_error_is_retried_then_succeeds(monkeypatch):
    attempts = {"n": 0}

    def flaky_get(url, params=None, headers=None, auth=None, timeout=None):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise requests.ConnectionError("boom")
        return FakeResponse({"items": [{"id": "ok"}]})

    monkeypatch.setattr("connectors.rest_api.safe_http.get", flaky_get)
    connector = RestApiConnector({"base_url": "https://x.invalid", "items_path": "items"}, {})
    result = connector.test_connection()
    assert result.ok is True
    assert attempts["n"] == 3


def test_exhausted_retries_surface_as_connector_error(monkeypatch):
    def always_fails(url, params=None, headers=None, auth=None, timeout=None):
        raise requests.ConnectionError("still down")

    monkeypatch.setattr("connectors.rest_api.safe_http.get", always_fails)
    connector = RestApiConnector({"base_url": "https://x.invalid", "items_path": "items"}, {})
    with pytest.raises(ConnectorError):
        connector._get({})


# --- Shopify: Dev Dashboard apps (client id + secret, 24 h tokens) ---------------------------

from connectors.shopify import ShopifyConnector  # noqa: E402

SHOP = {"shop_domain": "demo.myshopify.com"}
CLIENT = {"client_id": "cid", "client_secret": "secret"}


def _shopify(monkeypatch, credentials, tokens, statuses_by_token):
    """A connector whose token endpoint hands out `tokens` in order, and whose products
    endpoint answers each token with `statuses_by_token[token]` (200 by default)."""
    issued, seen = list(tokens), []

    def fake_token(self):
        if not issued:
            return FakeResponse({"error": "invalid_client"}, status_code=400)
        return FakeResponse({"access_token": issued.pop(0)})

    def fake_request(self, url, params):
        token = self._headers()["X-Shopify-Access-Token"]
        seen.append(token)
        status = statuses_by_token.get(token, 200)
        return FakeResponse({"products": [{"id": 1, "title": "Bag"}]} if status == 200 else {"errors": "x"}, status_code=status)

    monkeypatch.setattr(ShopifyConnector, "_request_token", fake_token)
    monkeypatch.setattr(ShopifyConnector, "_request", fake_request)
    return ShopifyConnector(SHOP, credentials), seen


def test_shopify_client_credentials_fetches_a_token_once(monkeypatch):
    connector, seen = _shopify(monkeypatch, CLIENT, ["t1"], {})
    assert connector.test_connection().ok
    connector.preview(limit=1)
    assert seen == ["t1", "t1"]


def test_shopify_expired_token_is_renewed_once(monkeypatch):
    connector, seen = _shopify(monkeypatch, CLIENT, ["old", "new"], {"old": 401})
    assert connector.test_connection().ok
    assert seen == ["old", "new"]


def test_shopify_refused_client_credentials_is_a_clear_error(monkeypatch):
    monkeypatch.setattr(ShopifyConnector, "_request_token", lambda self: FakeResponse({"error": "invalid_client"}, status_code=400))
    result = ShopifyConnector(SHOP, CLIENT).test_connection()
    assert not result.ok and "client id and secret" in result.message


def test_shopify_access_token_is_used_as_is(monkeypatch):
    def no_token(self):
        raise AssertionError("no token request with a shpat_ token")

    connector, seen = _shopify(monkeypatch, {"access_token": "shpat_x"}, [], {})
    monkeypatch.setattr(ShopifyConnector, "_request_token", no_token)
    assert connector.test_connection().ok
    assert seen == ["shpat_x"]


def test_shopify_access_token_rejected_is_not_retried(monkeypatch):
    connector, seen = _shopify(monkeypatch, {"access_token": "shpat_x"}, [], {"shpat_x": 401})
    result = connector.test_connection()
    assert not result.ok and "rejected" in result.message
    assert seen == ["shpat_x"]


# --- Magento: REST API + Integration credentials ---------------------------------------------

from connectors.magento import MagentoConnector, oauth_header  # noqa: E402

MAGENTO = {"store_url": "https://shop.example.com/", "page_size": 2}
INTEGRATION = {"consumer_key": "ck", "consumer_secret": "cs", "access_token": "at", "access_token_secret": "ats"}


def _magento_product(n, **extra):
    return {
        "id": n, "sku": f"SKU-{n}", "name": f"Shoe {n}", "price": 10.0 * n, "status": 1, "visibility": 4,
        "updated_at": "2026-11-16 10:00:00",
        "custom_attributes": [
            {"attribute_code": "url_key", "value": f"shoe-{n}"},
            {"attribute_code": "image", "value": f"/s/h/shoe-{n}.jpg"},
            {"attribute_code": "description", "value": "<p>Light</p>"},
        ],
        "extension_attributes": {"category_links": [{"category_id": "3"}], "stock_item": {"qty": 5, "is_in_stock": True, "manage_stock": True}},
        **extra,
    }


def _magento(monkeypatch, products, credentials=INTEGRATION, statuses=None):
    """Magento answers a page past the end with the last page again, like the real one."""
    calls = []

    def fake_request(self, url, params):
        calls.append((url, dict(params)))
        if url.endswith("/store/storeConfigs"):
            return FakeResponse([{"code": "default", "base_url": "https://shop.example.com/", "base_media_url": "https://cdn.example.com/media/"}])
        if url.endswith("/categories/list"):
            return FakeResponse({"items": [{"id": 3, "name": "Running", "level": 2}]})
        if url.endswith("/stockItems/lowStock"):
            return FakeResponse({"items": [{"product_id": 1, "qty": 0, "is_in_stock": False, "manage_stock": True}, {"product_id": 2, "qty": 7, "is_in_stock": True, "manage_stock": True}], "total_count": 2})
        if statuses:
            return FakeResponse({"message": "nope"}, status_code=statuses.pop(0))
        size, page = params["searchCriteria[pageSize]"], params["searchCriteria[currentPage]"]
        last = max(1, -(-len(products) // size))
        page = min(page, last)
        return FakeResponse({"items": products[(page - 1) * size: page * size], "total_count": len(products)})

    monkeypatch.setattr(MagentoConnector, "_request", fake_request)
    return MagentoConnector(MAGENTO, credentials), calls


def test_magento_pages_stop_at_total_count_not_on_an_empty_page(monkeypatch):
    connector, calls = _magento(monkeypatch, [_magento_product(n) for n in range(1, 6)])
    pages = list(connector.full_sync())
    assert [len(p.raw_records) for p in pages] == [2, 2, 1]
    assert [p.has_more for p in pages] == [True, True, False]
    listed = [params for url, params in calls if url.endswith("/V1/products")]
    assert listed[0]["searchCriteria[filterGroups][0][filters][0][field]"] == "status"
    assert listed[0]["searchCriteria[filterGroups][1][filters][0][value]"] == "2,3,4"


def test_magento_product_becomes_an_item_with_full_urls(monkeypatch):
    connector, _ = _magento(monkeypatch, [_magento_product(1)])
    raw = next(iter(connector.full_sync())).raw_records[0]
    item = connector.normalize_item(raw, {})
    assert item.external_id == "SKU-1"
    assert item.title == "Shoe 1"
    assert item.price == 10.0
    assert item.image == "https://cdn.example.com/media/catalog/product/s/h/shoe-1.jpg"
    assert item.url == "https://shop.example.com/shoe-1.html"
    assert item.categories == ["Running"]
    assert item.stock == 5
    assert item.description == "<p>Light</p>"
    assert not item.deleted


@pytest.mark.parametrize("stock_item,expected", [
    ({"qty": 0, "is_in_stock": False, "manage_stock": True}, 0),
    ({"qty": 0, "is_in_stock": True, "manage_stock": False}, None),
    ({"qty": 0, "is_in_stock": True, "manage_stock": True}, None),  # backorders
    ({}, None),
])
def test_magento_stock(stock_item, expected):
    assert MagentoConnector._stock(stock_item) == expected


def test_magento_stock_comes_from_the_stock_list_when_products_carry_none(monkeypatch):
    bare = [{**_magento_product(n), "extension_attributes": {"category_links": []}} for n in (1, 2, 3)]
    connector, calls = _magento(monkeypatch, bare)
    items = [connector.normalize_item(r, {}) for p in connector.full_sync() for r in p.raw_records]
    assert [i.stock for i in items] == [0, 7, None]  # out of stock, counted, not managed by the store
    assert sum(url.endswith("/stockItems/lowStock") for url, _ in calls) == 1  # read once per sync


def test_magento_disabled_product_is_dropped_on_incremental(monkeypatch):
    connector, calls = _magento(monkeypatch, [_magento_product(1, status=2)])
    page = next(iter(connector.incremental_sync({"last_updated_at": "2026-11-01 00:00:00"})))
    assert connector.normalize_item(page.raw_records[0], {}).deleted
    assert page.checkpoint["last_updated_at"]
    listed = [params for url, params in calls if url.endswith("/V1/products")][0]
    assert listed["searchCriteria[filterGroups][0][filters][0][field]"] == "updated_at"


def test_magento_bearer_refused_says_how_to_fix(monkeypatch):
    connector, _ = _magento(monkeypatch, [], credentials={"access_token": "at"}, statuses=[401])
    result = connector.test_connection()
    assert not result.ok
    assert "four values" in result.message and "standalone Bearer" in result.message


def test_magento_missing_store_url_is_a_clear_error():
    result = MagentoConnector({"store_url": "shop.example.com"}, INTEGRATION).test_connection()
    assert not result.ok and "store_url" in result.message


def test_magento_oauth_signature_matches_oauthlib():
    oauth1 = pytest.importorskip("oauthlib.oauth1")
    url = "https://shop.example.com/rest/default/V1/products"
    params = {"searchCriteria[pageSize]": 2, "searchCriteria[filterGroups][0][filters][0][value]": "2026-11-01 00:00:00"}
    ours = oauth_header("GET", url, params, INTEGRATION, nonce="abc", timestamp="1700000000")
    client = oauth1.Client("ck", client_secret="cs", resource_owner_key="at", resource_owner_secret="ats",
                           signature_method=oauth1.SIGNATURE_HMAC_SHA256, nonce="abc", timestamp="1700000000")
    from urllib.parse import urlencode, quote
    _, headers, _ = client.sign(url + "?" + urlencode(params, quote_via=quote))
    theirs = dict(part.strip().split("=", 1) for part in headers["Authorization"][len("OAuth "):].split(","))
    mine = dict(part.strip().split("=", 1) for part in ours[len("OAuth "):].split(","))
    assert mine["oauth_signature"] == theirs["oauth_signature"]


def test_magento_chosen_categories_only(monkeypatch):
    products = [_magento_product(1), {**_magento_product(2), "extension_attributes": {"category_links": [{"category_id": "9"}]}}]
    connector, _ = _magento(monkeypatch, products)
    connector.config = {**MAGENTO, "categories": ["Running"]}
    items = [connector.normalize_item(r, {}) for p in connector.full_sync() for r in p.raw_records]
    assert [i.deleted for i in items] == [False, True]  # category 9 is not a chosen one (not even named)


# --- Shopify: model and colour, as the LIKYLY app for Shopify sends them ---------------------

def _shopify_product(**fields):
    return {"id": 1, "title": "GOYA", "handle": "goya-verde", "variants": [{"price": "89.00"}], **fields}


def test_shopify_item_carries_its_model_and_handle_colour():
    item = ShopifyConnector(SHOP, {"access_token": "shpat_x"}).normalize_item(_shopify_product(), {})
    assert item.attributes["group_id"] == "goya"
    assert item.attributes["color"] == "verde"


def test_shopify_colour_option_wins_over_the_handle():
    one = _shopify_product(title="Trail Runner 2", handle="trail-runner-2", options=[{"name": "Couleur", "values": ["Bleu marine"]}])
    many = _shopify_product(title="Tote", handle="tote", options=[{"name": "Color", "values": ["Red", "Black"]}])
    connector = ShopifyConnector(SHOP, {"access_token": "shpat_x"})
    assert connector.normalize_item(one, {}).attributes == {"group_id": "trail-runner-2", "color": "Bleu marine"}
    assert connector.normalize_item(many, {}).attributes == {"group_id": "tote", "colors": ["Red", "Black"]}


def test_shopify_no_colour_when_the_handle_says_nothing_more():
    connector = ShopifyConnector(SHOP, {"access_token": "shpat_x"})
    for handle in ("goya", "goya-2", "sac-cuir"):  # same as the title, a number, nothing like the title
        attributes = connector.normalize_item(_shopify_product(handle=handle), {}).attributes
        assert "color" not in attributes and attributes["group_id"] == "goya"


def test_shopify_tenant_mapping_keeps_its_own_colour():
    item = ShopifyConnector(SHOP, {"access_token": "shpat_x"}).normalize_item(
        _shopify_product(vendor="Noir"), {"attributes": {"color": "vendor"}})
    assert item.attributes["color"] == "Noir" and item.attributes["group_id"] == "goya"
