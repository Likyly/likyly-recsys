"""Placement rules one_per_group and closest_color: one item per model, never the current
item's model, each model in its colour closest to the current item's."""
from colors import color_distance, parse_color
from conftest import Q
from placement_filters import apply_variant_rules
from test_placements import create_pdp_placement


def test_colours_from_names_and_codes():
    assert parse_color("#2E7D32") == (46, 125, 50)
    assert parse_color("2e7d32") == (46, 125, 50)
    assert parse_color("Vert") == parse_color("verde") == parse_color("GREEN")
    assert parse_color("bordeaux") == parse_color("burgundy")
    assert parse_color("vert foncé") == parse_color("vert")  # a known name inside
    assert parse_color(["navy", "white"]) == parse_color("marine")
    assert parse_color("") is None and parse_color(None) is None and parse_color("xyz") is None
    brown, cognac, blue = parse_color("marron"), parse_color("cognac"), parse_color("bleu")
    assert color_distance(brown, cognac) < color_distance(brown, blue)


def item(item_id, group=None, color=None, title=None):
    props = {k: v for k, v in {"group_id": group, "color": color}.items() if v is not None}
    return {"item_id": item_id, "title": title or item_id, "score": 1.0, "properties": props, "explanation": None}


def rules(**extra):
    return {"business_rules": {"one_per_group": True, **extra}}


def test_one_per_model_never_the_current_one():
    ranked = [item("goya-black", "goya"), item("ibiza-red", "ibiza"), item("goya-red", "goya"), item("solo"), item("ibiza-blue", "ibiza")]
    current = item("goya-green", "goya", "vert")
    kept = apply_variant_rules(ranked, placement=rules(), current=current, variants_for=lambda g: {})
    assert [i["item_id"] for i in kept] == ["ibiza-red", "solo"]
    # Off by default: nothing changes.
    assert apply_variant_rules(ranked, placement={}, current=current, variants_for=lambda g: {}) == ranked


def test_the_cart_models_are_left_out_too():
    ranked = [item("goya-camel", "goya"), item("ibiza-red", "ibiza"), item("ranelagh-rose", "ranelagh")]
    kept = apply_variant_rules(ranked, placement=rules(), current=None, variants_for=lambda g: {}, cart=[item("goya-verde", "goya")])
    assert [i["item_id"] for i in kept] == ["ibiza-red", "ranelagh-rose"]


def test_title_groups_items_with_the_same_title():
    ranked = [item("a", title="IBIZA"), item("b", title=" ibiza "), item("c", title="GOYA")]
    kept = apply_variant_rules(ranked, placement=rules(group_by="title"), current=item("x", title="Goya"), variants_for=lambda g: {})
    assert [i["item_id"] for i in kept] == ["a"]


def test_each_model_in_its_closest_colour():
    ranked = [item("ibiza-black", "ibiza", "noir"), item("ranelagh-red", "ranelagh", "rouge")]
    variants = {
        "ibiza": [item("ibiza-black", "ibiza", "noir"), item("ibiza-olive", "ibiza", "kaki"), item("ibiza-blue", "ibiza", "bleu")],
        "ranelagh": [item("ranelagh-red", "ranelagh", "rouge")],
    }
    current = item("goya-green", "goya", "verde")
    shown = apply_variant_rules(ranked, placement=rules(closest_color=True), current=current, variants_for=lambda g: variants)
    assert [i["item_id"] for i in shown] == ["ibiza-olive", "ranelagh-red"]
    assert shown[0]["score"] == 1.0  # keeps the rank the model earned
    # Current item without a colour: the ranked variants stay.
    plain = apply_variant_rules(ranked, placement=rules(closest_color=True), current=item("goya", "goya"), variants_for=lambda g: variants)
    assert [i["item_id"] for i in plain] == ["ibiza-black", "ranelagh-red"]


BAGS = [
    ("goya-verde", "GOYA", "verde", 5), ("goya-negro", "GOYA", "negro", 5), ("goya-marron", "GOYA", "marron", 5),
    ("ibiza-negro", "IBIZA", "negro", 5), ("ibiza-kaki", "IBIZA", "kaki", 0), ("ibiza-verde-oscuro", "IBIZA", "verde oscuro", 5),
    ("castellana-burgundy", "CASTELLANA", "burgundy", 5), ("castellana-marron", "CASTELLANA", "marron", 5),
    ("ranelagh-rojo", "RANELAGH", "rojo", 5),
]


def test_through_the_api_like_a_shop_with_one_product_per_colour(http, tenant):
    for item_id, title, color, stock in BAGS:
        response = http.put(f"/items/{item_id}", params=Q, headers=tenant.secret, json={
            "title": title, "description": f"{title.lower()} leather handbag",
            "properties": {"category": "bags", "color": color, "stock": stock},
        })
        assert response.status_code == 201, response.text
    create_pdp_placement(
        http, tenant, slug="other-models", strategy="popular", limit=4,
        filters={"in_stock_only": True},
        business_rules={"one_per_group": True, "group_by": "title", "closest_color": True},
    )
    for route, headers in (("recommend", tenant.public), ("preview", tenant.secret)):
        response = http.post(f"/placements/other-models/{route}", headers=headers, json={"context": {"current_item_id": "goya-verde"}})
        assert response.status_code == 200, response.text
        ids = [i["item_id"] for i in response.json()["items"]]
        titles = [i["title"] for i in response.json()["items"]]
        assert "GOYA" not in titles, (route, ids)  # never the current model
        assert len(titles) == len(set(titles)) == 3, (route, ids)  # one per model, 3 other models
        assert "ibiza-verde-oscuro" in ids  # closest to green, and in stock (kaki is out)
        assert "ranelagh-rojo" in ids
        assert any(i.startswith("castellana-") for i in ids)


def test_cart_block_never_offers_another_colour_of_a_bag_in_the_cart(http, tenant):
    for item_id, title, color, stock in BAGS:
        http.put(f"/items/{item_id}", params=Q, headers=tenant.secret, json={"title": title, "properties": {"color": color, "stock": stock}})
    create_pdp_placement(
        http, tenant, slug="cart-models", context_type="cart", strategy="popular", limit=4,
        signals={"required": [], "optional": ["cart_item_ids"]},
        business_rules={"exclude_cart_items": True, "one_per_group": True, "group_by": "title"},
    )
    response = http.post("/placements/cart-models/recommend", headers=tenant.public, json={"context": {"cart_item_ids": ["goya-verde", "ranelagh-rojo"]}})
    assert response.status_code == 200, response.text
    titles = [i["title"] for i in response.json()["items"]]
    assert titles and not {"GOYA", "RANELAGH"} & set(titles)
    assert len(titles) == len(set(titles))


def test_a_pinned_bag_takes_its_model_place(http, tenant):
    """One item per model holds for the merchant's products put forward too."""
    for item_id, title, color, stock in BAGS:
        http.put(f"/items/{item_id}", params=Q, headers=tenant.secret, json={"title": title, "properties": {"color": color, "stock": stock}})
    create_pdp_placement(
        http, tenant, slug="pinned-models", strategy="popular", limit=4, filters={"in_stock_only": True},
        business_rules={"one_per_group": True, "group_by": "title", "closest_color": True, "pinned_item_ids": ["castellana-burgundy"]},
    )
    response = http.post("/placements/pinned-models/recommend", headers=tenant.public, json={"context": {"current_item_id": "goya-verde"}})
    ids = [i["item_id"] for i in response.json()["items"]]
    titles = [i["title"] for i in response.json()["items"]]
    assert ids[0] == "castellana-burgundy"
    assert len(titles) == len(set(titles)) and "castellana-marron" not in ids


def test_a_pinned_bag_of_the_model_shown_stays_out(http, tenant):
    """Another colour of the product on the page is never put forward on that page, even pinned
    (the merchant pinned both CASTELLANA colours in the similar block)."""
    for item_id, title, color, stock in BAGS:
        http.put(f"/items/{item_id}", params=Q, headers=tenant.secret, json={"title": title, "properties": {"color": color, "stock": stock}})
    create_pdp_placement(
        http, tenant, slug="pinned-self", strategy="popular", limit=4,
        business_rules={"one_per_group": True, "group_by": "title", "pinned_item_ids": ["castellana-burgundy", "castellana-marron"]},
    )
    response = http.post("/placements/pinned-self/recommend", headers=tenant.public, json={"context": {"current_item_id": "castellana-marron"}})
    assert response.status_code == 200, response.text
    titles = [i["title"] for i in response.json()["items"]]
    assert titles and "CASTELLANA" not in titles


def test_never_the_same_model_in_two_blocks_of_a_page(http, tenant):
    """exclude_item_ids (what the blocks above show) leaves out those models, not only those items:
    IBIZA black in one block, no IBIZA in another colour in the next."""
    for item_id, title, color, stock in BAGS:
        http.put(f"/items/{item_id}", params=Q, headers=tenant.secret, json={"title": title, "properties": {"color": color, "stock": stock}})
    create_pdp_placement(
        http, tenant, slug="second-block", strategy="popular", limit=4,
        business_rules={"one_per_group": True, "group_by": "title", "closest_color": True},
    )
    response = http.post("/placements/second-block/recommend", headers=tenant.public, json={"context": {"current_item_id": "goya-verde", "exclude_item_ids": ["ibiza-negro"]}})
    assert response.status_code == 200, response.text
    titles = [i["title"] for i in response.json()["items"]]
    assert titles and not {"GOYA", "IBIZA"} & set(titles)


def test_a_small_block_still_finds_the_next_model(http, tenant):
    """Two products asked, many colours of the models already in the cart ranked first: the
    block still gets the next model, not popular items from elsewhere."""
    colours = ["noir", "rouge", "bleu", "vert", "beige", "camel", "gris", "rose"]
    for model in ("GOYA", "RANELAGH", "CASTELLANA"):
        for colour in colours:
            http.put(f"/items/{model.lower()}-{colour}", params=Q, headers=tenant.secret, json={"title": model, "description": "leather handbag bag", "properties": {"color": colour}})
    http.put("/items/ibiza-beige", params=Q, headers=tenant.secret, json={"title": "IBIZA", "description": "leather handbag bag", "properties": {"color": "beige"}})
    for i in range(6):
        http.put(f"/items/dress-{i}", params=Q, headers=tenant.secret, json={"title": f"Dress {i}", "description": "silk evening dress"})
    create_pdp_placement(
        http, tenant, slug="small-bundle", strategy="content", limit=2,
        business_rules={"one_per_group": True, "group_by": "title"},
    )
    context = {"current_item_id": "castellana-camel", "cart_item_ids": ["goya-camel", "ranelagh-rouge"]}
    response = http.post("/placements/small-bundle/recommend", headers=tenant.public, json={"context": context, "limit": 2})
    assert response.status_code == 200, response.text
    assert response.json()["items"][0]["title"] == "IBIZA", [i["title"] for i in response.json()["items"]]


def test_two_pinned_colours_of_one_bag_show_once(http, tenant):
    for item_id, title, color, stock in BAGS:
        http.put(f"/items/{item_id}", params=Q, headers=tenant.secret, json={"title": title, "properties": {"color": color, "stock": stock}})
    create_pdp_placement(
        http, tenant, slug="pinned-twice", strategy="popular", limit=4,
        business_rules={"one_per_group": True, "group_by": "title", "pinned_item_ids": ["castellana-burgundy", "castellana-marron"]},
    )
    response = http.post("/placements/pinned-twice/recommend", headers=tenant.public, json={"context": {"current_item_id": "goya-verde"}})
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert items[0]["item_id"] == "castellana-burgundy"
    assert [i["title"] for i in items].count("CASTELLANA") == 1


def test_excluded_products_never_show_pinned_or_not(http, tenant):
    """business_rules.excluded_item_ids: the merchant's products this block never shows, even
    pinned, even when the strategy ranks them first."""
    for item_id, title, color, stock in BAGS:
        http.put(f"/items/{item_id}", params=Q, headers=tenant.secret, json={"title": title, "properties": {"color": color, "stock": stock}})
    create_pdp_placement(
        http, tenant, slug="with-exclusions", strategy="popular", limit=8,
        business_rules={"pinned_item_ids": ["ranelagh-rojo"], "excluded_item_ids": ["ranelagh-rojo", "goya-negro", "ibiza-negro"]},
    )
    response = http.post("/placements/with-exclusions/recommend", headers=tenant.public, json={"context": {"current_item_id": "goya-verde"}})
    assert response.status_code == 200, response.text
    ids = [i["item_id"] for i in response.json()["items"]]
    assert ids and not {"ranelagh-rojo", "goya-negro", "ibiza-negro"} & set(ids), ids
    # Stored and read back like the other rules.
    placement = http.get("/placements/with-exclusions", headers=tenant.secret).json()
    assert placement["business_rules"]["excluded_item_ids"] == ["ranelagh-rojo", "goya-negro", "ibiza-negro"]
