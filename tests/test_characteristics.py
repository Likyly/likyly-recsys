"""What LIKYLY reads in each product, chosen in the console (connector settings): the fields found
in the source, and the Pro-only save."""
import pytest

import db
from connectors.field_mapping import field_paths, resolve_path
from test_data_sources import FakeResponse

MISSIONS = [
    {"id": "m1", "title": {"fr": "Vol de nuit", "en": "Night flight"}, "level": 3, "tags": ["nuit", "ifr"], "legs": [{"from": "LFPG"}], "note": None},
    {"id": "m2", "title": {"fr": "Alpes"}, "level": 5, "tags": [], "note": "vent fort"},
]
MAPPING = {"external_id": "id", "title": "title.fr", "attributes": {"level": "level"}}


@pytest.fixture
def workspace(http, api, monkeypatch, request):
    uid = f"uid-{request.node.name}"[:60]
    client_id, secret, _ = db.create_client_for_supabase_user(uid, uid)
    monkeypatch.setattr("connectors.rest_api.RestApiConnector._request", lambda self, params: FakeResponse({"missions": MISSIONS}))
    monkeypatch.setattr("db.SYNC_COOLDOWN_SECONDS", 0)
    api.app.dependency_overrides[api.get_current_supabase_user_id] = lambda: uid
    yield client_id, {"X-API-Key": secret}
    api.app.dependency_overrides.pop(api.get_current_supabase_user_id, None)


def _rest_source(http, headers):
    return http.post("/data-sources", headers=headers, json={
        "name": "missions", "type": "rest_api", "product_type": "missions", "sync_mode": "full",
        "config": {"base_url": "https://example.invalid/catalog", "items_path": "missions"}, "field_mapping": MAPPING,
    }).json()["id"]


def test_field_paths_are_all_paths_a_mapping_can_name():
    paths = {f["path"]: f["example"] for f in field_paths(MISSIONS)}
    assert paths == {
        "id": "m1", "title.fr": "Vol de nuit", "title.en": "Night flight", "level": "3", "tags": "nuit, ifr",
        "legs[0].from": "LFPG", "note": "vent fort",
    }
    assert all(any(resolve_path(m, p) is not None for m in MISSIONS) for p in paths)


def test_field_paths_skip_keys_a_path_cannot_name():
    assert field_paths([{"a.b": 1, "c[0]": 2, "ok": "x" * 100}]) == [{"path": "ok", "example": "x" * 79 + "…"}]


def test_fields_of_a_source(http, workspace):
    _, headers = workspace
    body = http.get(f"/clients/me/data-sources/{_rest_source(http, headers)}/fields").json()
    assert body["mapping"] == MAPPING and body["readable"] is True and body["error"] is None
    assert {"path": "title.en", "example": "Night flight"} in body["fields"]
    assert http.get("/clients/me/data-sources/999999/fields").status_code == 404


def test_a_push_source_has_nothing_to_read(http, workspace):
    _, headers = workspace
    ds_id = http.post("/data-sources", headers=headers, json={"name": "wc", "type": "woocommerce", "product_type": "shop", "config": {}}).json()["id"]
    body = http.get(f"/clients/me/data-sources/{ds_id}/fields").json()
    assert body["readable"] is False and body["fields"] == []
    assert body["mapping"]["title"] == "name"  # the connector's defaults are shown


def test_an_unreachable_source_says_why(http, workspace, monkeypatch):
    _, headers = workspace
    ds_id = _rest_source(http, headers)

    def down(self, params):
        raise RuntimeError("no answer")
    monkeypatch.setattr("connectors.rest_api.RestApiConnector._request", down)
    body = http.get(f"/clients/me/data-sources/{ds_id}/fields").json()
    assert body["fields"] == [] and "no answer" in body["error"]


def test_free_cannot_change_what_is_read(http, workspace):
    client_id, headers = workspace
    ds_id = _rest_source(http, headers)
    refused = http.put(f"/clients/me/data-sources/{ds_id}/field-mapping", json={"mapping": {**MAPPING, "attributes": {}}})
    assert refused.status_code == 403 and "Pro" in refused.json()["detail"]
    assert db.get_data_source(client_id, ds_id)["field_mapping"] == MAPPING


def test_pro_changes_reach_the_whole_catalog_at_the_next_sync(http, workspace):
    client_id, headers = workspace
    db.set_client_plan(client_id, db.PLAN_PRO)
    ds_id = _rest_source(http, headers)
    http.post(f"/data-sources/{ds_id}/sync", headers=headers, json={"mode": "full"})
    db.update_data_source(client_id, ds_id, cursor={"last_updated_since": "2026-12-01"})

    saved = http.put(f"/clients/me/data-sources/{ds_id}/field-mapping", json={"mapping": {
        "title": "title.fr", "description": "note", "attributes": {"tags": " tags ", "difficulty": "level"},
    }})
    assert saved.status_code == 200, saved.text
    assert saved.json()["field_mapping"] == {"external_id": "id", "title": "title.fr", "description": "note", "attributes": {"tags": "tags", "difficulty": "level"}}
    assert not db.get_data_source(client_id, ds_id).get("cursor")

    http.post(f"/clients/me/data-sources/{ds_id}/sync", json={"mode": "full"})
    item = http.get("/items/m1", params={"data_product_type": "missions"}, headers=headers).json()
    assert item["properties"] == {"tags": ["nuit", "ifr"], "difficulty": 3}


@pytest.mark.parametrize("mapping, why", [
    ({**MAPPING, "external_id": "level"}, "identifies"),
    ({"external_id": "id"}, "title"),
    ({**MAPPING, "brand": "level"}, "Unknown"),
    ({**MAPPING, "attributes": {"price": "level"}}, "already"),
    ({**MAPPING, "attributes": {"": "level"}}, "name"),
    ({**MAPPING, "attributes": {"a": ""}}, "'a'"),
    ({**MAPPING, "attributes": {f"c{i}": "level" for i in range(51)}}, "50"),
])
def test_refused_mappings(http, workspace, mapping, why):
    client_id, headers = workspace
    db.set_client_plan(client_id, db.PLAN_PRO)
    ds_id = _rest_source(http, headers)
    refused = http.put(f"/clients/me/data-sources/{ds_id}/field-mapping", json={"mapping": mapping})
    assert refused.status_code == 422 and why in refused.json()["detail"]
    assert db.get_data_source(client_id, ds_id)["field_mapping"] == MAPPING
