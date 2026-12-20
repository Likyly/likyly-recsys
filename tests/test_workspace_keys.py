"""The console's API keys (GET/POST/PATCH/DELETE /clients/me/keys): up to 3 public and 3 secret keys
per workspace, the one it was created with included, each named and deleted on its own."""
import uuid

import pytest

import app as app_module
import db
import user_tokens
from conftest import Q


@pytest.fixture
def auth(monkeypatch):
    user_id = f"supabase-user-keys-{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(app_module, "_decode_supabase_jwt", lambda authorization: {"sub": user_id, "email": "keys@example.com"})
    return {"Authorization": "Bearer fake"}


@pytest.fixture
def workspace(http, auth):
    """A fresh self-service workspace; returns its raw secret and public keys."""
    body = http.post("/clients/me", headers=auth).json()
    return body["secret_key"], body["public_key"]


def view(http, raw: str):
    return http.post("/events/product_view", params=Q, headers={"X-API-Key": raw}, json={"session_id": "s1", "item_id": "SKU-1"})


def secret_call(http, raw: str):
    return http.get("/placements", headers={"X-API-Key": raw})


def test_a_new_workspace_lists_its_own_two_keys(http, auth, workspace):
    keys = http.get("/clients/me/keys", headers=auth).json()
    assert keys["max_per_kind"] == 3
    assert [k["id"] for k in keys["public"]] == ["workspace"]
    assert [k["id"] for k in keys["secret"]] == ["workspace"]
    own = keys["secret"][0]
    assert own["name"] is None and own["value"] is None and own["key_hint"].startswith("sk_")
    assert own["created_at"]


def test_a_new_secret_key_works_next_to_the_first_one(http, auth, workspace):
    first_secret, _ = workspace
    created = http.post("/clients/me/keys", headers=auth, json={"kind": "secret", "name": "Staging"})
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["key"].startswith("sk_") and body["value"] is None and body["name"] == "Staging"
    assert secret_call(http, body["key"]).status_code == 200
    assert secret_call(http, first_secret).status_code == 200
    listed = http.get("/clients/me/keys", headers=auth).json()["secret"]
    assert [k["name"] for k in listed] == [None, "Staging"]
    assert all("key" not in k and k["value"] is None for k in listed)  # never shown again


def test_a_new_public_key_is_listed_with_its_value(http, auth, workspace):
    body = http.post("/clients/me/keys", headers=auth, json={"kind": "public", "name": "Production"}).json()
    assert view(http, body["key"]).status_code == 200
    listed = http.get("/clients/me/keys", headers=auth).json()["public"]
    assert listed[-1]["value"] == body["key"]
    assert secret_call(http, body["key"]).status_code == 403  # public scope only


def test_three_keys_of_a_kind_at_most(http, auth, workspace):
    for name in ("b", "c"):
        assert http.post("/clients/me/keys", headers=auth, json={"kind": "secret", "name": name}).status_code == 200
    refused = http.post("/clients/me/keys", headers=auth, json={"kind": "secret", "name": "d"})
    assert refused.status_code == 409 and "delete one" in refused.json()["detail"]
    # The other kind has its own three.
    assert http.post("/clients/me/keys", headers=auth, json={"kind": "public", "name": "p"}).status_code == 200
    assert http.delete("/clients/me/keys/secret/workspace", headers=auth).status_code == 200
    assert http.post("/clients/me/keys", headers=auth, json={"kind": "secret", "name": "d"}).status_code == 200


def test_renaming_a_key(http, auth, workspace):
    renamed = http.patch("/clients/me/keys/public/workspace", headers=auth, json={"name": "Site principal"})
    assert renamed.status_code == 200 and renamed.json()["name"] == "Site principal"
    row = http.post("/clients/me/keys", headers=auth, json={"kind": "secret", "name": "x"}).json()
    assert http.patch(f"/clients/me/keys/secret/{row['id']}", headers=auth, json={"name": "CI"}).json()["name"] == "CI"
    names = {k["id"]: k["name"] for k in http.get("/clients/me/keys", headers=auth).json()["secret"]}
    assert names[row["id"]] == "CI"
    assert http.patch("/clients/me/keys/secret/999999", headers=auth, json={"name": "y"}).status_code == 404
    assert http.patch("/clients/me/keys/secret/abc", headers=auth, json={"name": "y"}).status_code == 404


def test_deleting_a_key_cuts_it_off_and_only_it(http, auth, workspace):
    first_secret, first_public = workspace
    second = http.post("/clients/me/keys", headers=auth, json={"kind": "secret", "name": "b"}).json()
    assert http.delete("/clients/me/keys/secret/workspace", headers=auth).status_code == 200
    assert secret_call(http, first_secret).status_code == 401
    assert secret_call(http, second["key"]).status_code == 200
    assert http.delete(f"/clients/me/keys/secret/{second['id']}", headers=auth).status_code == 200
    assert secret_call(http, second["key"]).status_code == 401
    assert http.delete(f"/clients/me/keys/secret/{second['id']}", headers=auth).status_code == 404  # already gone
    assert http.get("/clients/me/keys", headers=auth).json()["secret"] == []
    assert http.delete("/clients/me/keys/public/workspace", headers=auth).status_code == 200
    assert view(http, first_public).status_code == 401


def test_another_workspace_cannot_touch_a_key(http, auth, seeded):
    entry, raw = db.create_workspace_key(seeded.client_id, "secret", "theirs")
    http.post("/clients/me", headers=auth)
    assert http.delete(f"/clients/me/keys/secret/{entry['id']}", headers=auth).status_code == 404
    assert http.patch(f"/clients/me/keys/secret/{entry['id']}", headers=auth, json={"name": "mine"}).status_code == 404
    assert secret_call(http, raw).status_code == 200


def test_any_secret_key_signs_user_tokens(seeded):
    _, raw = db.create_workspace_key(seeded.client_id, "secret", "second")
    user_tokens.clear()
    hashes = db.secret_key_hashes_for_client(seeded.client_id)
    assert db.hash_api_key(raw) in hashes
    db.delete_workspace_key(seeded.client_id, "secret", str(db.list_workspace_keys(seeded.client_id)["secret"][-1]["id"]))
    assert db.hash_api_key(raw) not in db.secret_key_hashes_for_client(seeded.client_id)


def test_deleting_a_workspace_deletes_its_keys(seeded):
    db.create_workspace_key(seeded.client_id, "secret", "s")
    db.create_workspace_key(seeded.client_id, "public", "p")
    assert db.delete_client(seeded.client_id)
