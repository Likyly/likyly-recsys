"""The characteristics that count in the similarity between products: the calculation, the engine
with and without them, and the console's routes."""
import numpy as np
import pytest

import attribute_similarity as sim
import db
import modelData
import recommender
from attribute_similarity import AttributeIndex, BlendedSimilarity, describe

CATALOG = "missions"
# Six flights whose texts say the same thing: only the characteristics tell them apart.
FLIGHTS = {
    "a": {"aircraft": "Cessna 172", "level": 1, "tags": ["nuit", "ifr"]},
    "b": {"aircraft": "Airbus A320", "level": 5, "tags": ["jour"]},
    "c": {"aircraft": "cessna 172 ", "level": 4, "tags": ["jour"]},
    "d": {"aircraft": "Spitfire", "level": 1, "tags": ["nuit", "ifr"]},
    "e": {"aircraft": "Spitfire", "level": 5, "tags": []},
    "f": {"level": 3},
}


@pytest.fixture
def pro(http, api, request):
    uid = f"uid-{request.node.name}"[:60]
    client_id, secret, _ = db.create_client_for_supabase_user(uid, uid)
    db.set_client_plan(client_id, db.PLAN_PRO)
    for item_id, properties in FLIGHTS.items():
        r = http.put(f"/items/{item_id}", params={"data_product_type": CATALOG}, headers={"X-API-Key": secret},
                     json={"title": f"Vol {item_id}", "description": "Décollage puis atterrissage en montagne", "properties": properties})
        assert r.status_code in (200, 201), r.text
    api.app.dependency_overrides[api.get_current_supabase_user_id] = lambda: uid
    yield client_id
    api.app.dependency_overrides.pop(api.get_current_supabase_user_id, None)


URL = f"/clients/me/indexes/{CATALOG}/similarity"


def ranked(client_id, item_id, count=5, **kw):
    work_id = db.resolve_internal_ids(client_id, CATALOG, db.KIND_ITEM, [item_id])[item_id]
    records = recommender.rec_content(client_id, CATALOG, work_id, count, **kw)
    names = db.resolve_external_ids(client_id, CATALOG, db.KIND_ITEM, [int(r["work_id"]) for r in records])
    return [names[int(r["work_id"])] for r in records]


# --- the calculation ---

def closeness(values, i=0):
    row = AttributeIndex(range(len(values)), {"x": values}).columns["x"].row(i)
    return None if row is None else [round(float(v), 2) for v in row]


def test_text_is_the_same_or_not():
    assert closeness(["Cessna 172", " cessna  172", "A320", None]) == [1, 1, 0, 0]
    assert closeness([True, False, True]) == [1, 0, 1]
    assert closeness([None, "x"]) is None


def test_a_list_counts_its_shared_values():
    assert closeness([["a", "b"], ["a"], ["a", "b", "c", "d"], ["z"], []]) == [1, 0.5, 0.5, 0, 0]


def test_a_number_counts_how_close_it_is():
    assert closeness([100, 100, 110, 500, None] + [0, 400] * 20)[:5] == [1, 1, 0.9, 0, 0]
    assert closeness([5, 5, 5]) == [1, 1, 1]


def test_weights_share_the_score_with_the_texts():
    text = np.array([[1.0, 0.4, 0.2]] * 3)
    index = AttributeIndex([1, 2, 3], {"x": ["a", "b", "a"], "gone": [None, "b", "a"]})
    row = BlendedSimilarity(text, index, {"x": 1})[0]
    assert row[1:].round(3).tolist() == [0.75, 0.625]       # texts brought to 0..1, then 3/4 + 1/4
    assert BlendedSimilarity(text, index, {"x": 3})[0, 2] == 0.75
    assert BlendedSimilarity(text, index, {"x": 0.5})[0, 2] == (3 * 0.5 + 0.5) / 3.5   # low: a seventh of the score
    # A characteristic the product doesn't have isn't counted at all.
    assert BlendedSimilarity(text, index, {"x": 1, "gone": 3})[0].tolist() == row.tolist()


def test_describe_says_what_can_tell_products_apart():
    items = [{"brand": b, "ref": f"r{i}", "lang": "fr", "price": i, "photo": f"https://x/{i}", "url": "u", "category": "c", "categories": ["c"]}
             for i, b in enumerate(["Nike", "Nike", "Asics"] * 5)]
    found = {c["name"]: c for c in describe(items)}
    assert set(found) == {"brand", "ref", "lang", "price", "category"}
    assert found["brand"]["issue"] is None and found["brand"]["examples"][0] == "Nike"
    assert found["ref"]["issue"] == "unique" and found["lang"]["issue"] == "same"
    assert found["price"]["kind"] == "number" and found["price"]["issue"] is None
    assert "categories" in {c["name"] for c in describe([{"category": "a", "categories": ["a", "b"]}] * 2)}
    assert describe([None, {}]) == []


def test_a_number_with_one_value_tells_nothing_apart_and_examples_read_well():
    items = [{"price": 0.0, "new": True}, {"price": 0.0, "new": False}, {"new": False}, {"new": True}]
    found = {c["name"]: c for c in describe(items)}
    assert found["price"]["issue"] == "same" and found["price"]["examples"] == ["0"]
    assert found["new"]["issue"] is None and sorted(found["new"]["examples"]) == ["false", "true"]


# --- the engine ---

def test_nothing_chosen_changes_nothing(pro):
    assert isinstance(recommender._catalog_similarity(pro, CATALOG)[1], modelData.TextSimilarity)
    assert ranked(pro, "a") == ranked(pro, "a", weights={})


def test_a_characteristic_brings_its_products_first(pro):
    assert ranked(pro, "a", weights={"aircraft": sim.STRONG})[0] == "c"
    assert ranked(pro, "a", weights={"tags": sim.STRONG})[0] == "d"


def test_the_saved_choice_reaches_every_ranking_by_likeness(http, pro):
    assert http.put(URL, json={"weights": {"aircraft": 3, "level": 0}}).status_code == 200
    work = db.resolve_internal_ids(pro, CATALOG, db.KIND_ITEM, list(FLIGHTS))
    assert ranked(pro, "a")[0] == "c"
    assert recommender.rec_session(pro, CATALOG, [work["a"]], 3)[0]["work_id"] == work["c"]
    assert recommender.rec_hybrid(pro, CATALOG, None, work["a"], 3)[0]["work_id"] == work["c"]
    # A product whose characteristic changes is ranked with its new one at once.
    secret = db.regenerate_secret_key(pro)
    http.put("/items/c", params={"data_product_type": CATALOG}, headers={"X-API-Key": secret},
             json={"title": "Vol c", "description": "Décollage puis atterrissage en montagne", "properties": {"aircraft": "Spitfire"}})
    _, similarity, position = recommender._catalog_similarity(pro, CATALOG)
    same = similarity.closeness(position[work["d"]])["aircraft"]
    assert {i for i, w in work.items() if same[position[w]] == 1} == {"c", "d", "e"}
    # Back on Free: the choice is kept but doesn't apply.
    db.set_client_plan(pro, db.PLAN_FREE)
    assert isinstance(recommender._catalog_similarity(pro, CATALOG)[1], modelData.TextSimilarity)
    assert db.get_catalog_similarity(pro, CATALOG) == {"aircraft": 3}


# --- the routes ---

def test_the_three_levels_are_saved_as_chosen(http, pro):
    chosen = {"aircraft": 0.5, "level": 1, "tags": 3}
    saved = http.put(URL, json={"weights": chosen}).json()
    assert {c["name"]: c["weight"] for c in saved["characteristics"]} == db.get_catalog_similarity(pro, CATALOG) == chosen


def test_settings_and_save(http, pro):
    body = http.get(URL).json()
    assert body["editable"] is True and body["item_count"] == 6
    assert {c["name"]: c["weight"] for c in body["characteristics"]} == {"aircraft": 0, "level": 0, "tags": 0}
    http.patch(f"/clients/me/indexes/{CATALOG}", json={"label": "Mes missions"})
    saved = http.put(URL, json={"weights": {"aircraft": 1, "tags": 3}}).json()
    assert {c["name"]: c["weight"] for c in saved["characteristics"]} == {"aircraft": 1, "level": 0, "tags": 3}
    assert db.catalog_labels(pro)[CATALOG] == "Mes missions"
    http.patch(f"/clients/me/indexes/{CATALOG}", json={"label": "Renommé"})
    assert db.get_catalog_similarity(pro, CATALOG) == {"aircraft": 1, "tags": 3}
    http.put(URL, json={"weights": {}})
    assert db.get_catalog_similarity(pro, CATALOG) == {}


def test_preview_compares_and_saves_nothing(http, pro):
    body = http.post(f"{URL}/preview", json={"item_id": "a", "weights": {"aircraft": 3}}).json()
    assert body["tried"][0]["item_id"] == "c" and body["tried"][0]["shared"] == ["aircraft"]
    assert all(i["shared"] == [] for i in body["current"])
    assert len(body["current"]) == len(body["tried"]) == 5
    assert db.get_catalog_similarity(pro, CATALOG) == {}
    assert http.post(f"{URL}/preview", json={"item_id": "nope", "weights": {}}).status_code == 404


@pytest.mark.parametrize("weights", [{"aircraft": 2}, {"aircraft": 0.4}, {"aircraft": -1}, {"brand": 1}])
def test_refused_choices(http, pro, weights):
    assert http.put(URL, json={"weights": weights}).status_code == 422


def test_free_sees_but_does_not_choose(http, pro):
    db.set_client_plan(pro, db.PLAN_FREE)
    assert http.get(URL).json()["editable"] is False
    assert http.put(URL, json={"weights": {"aircraft": 1}}).status_code == 403
    assert http.post(f"{URL}/preview", json={"item_id": "a", "weights": {}}).status_code == 403
    assert http.get("/clients/me/indexes/nope/similarity").status_code == 404
